import { useMemo, useState } from 'react'
import { Asset, BTCReport, BTCReportStatus, BTCTenMinuteReport, Entry, Flow, Overview, label, num, time, usd, usePolling } from './operator-api'

type SafeSettings = {
  features: Record<string, boolean>
  models: { openai: string | null; anthropic: string | null }
  providers: Record<string, boolean>
  notifications: Record<string, boolean>
  limits: Record<string, number>
  market_data: Record<string, number>
  risk: Record<string, string | null>
}
type Health = { service: string; timestamp_utc: string; live_ingestion_enabled: boolean; ai_enabled: boolean; alerts_enabled: boolean; paper_collection_enabled: boolean; trading_enabled: boolean; services: { service: string; updated_at: string; state: string; detail: string }[]; source_health: { source: string; state: string; detail: string; heartbeat_at_utc: string; last_success_at_utc: string | null }[]; budget: Overview['budget']; queue: Overview['queue']; warning: string }
type Readiness = { ready: boolean; checks: Record<string, boolean>; live_ingestion_enabled: boolean; ai_enabled: boolean; alerts_enabled: boolean; queue: Overview['queue']; budget: Overview['budget'] }

function PageState({ error, loading }: { error: string | null; loading: boolean }) {
  if (error) return <div className="alert" role="alert">Current operator data is unavailable: {error}. No stale values are shown.</div>
  if (loading) return <p className="muted" role="status">Loading current evidence…</p>
  return null
}

function AssetTabs({ asset, setAsset }: { asset: Asset; setAsset: (asset: Asset) => void }) {
  return <div className="tabs compact-tabs">{(['GOLD', 'BTC'] as const).map(value => <button key={value} className={asset === value ? 'chosen' : ''} onClick={() => setAsset(value)}>{value === 'GOLD' ? 'Gold' : 'Bitcoin'}</button>)}</div>
}

function FlowDetails({ title, flow }: { title: string; flow: Flow }) {
  return <article className="panel evidence-panel"><div className="section-head"><h2>{title}</h2><span className="tag">{flow.trade_count.toLocaleString()} trades</span></div><dl className="facts"><dt>Aggressive buys</dt><dd>{num(flow.buy_contracts)} contracts</dd><dt>Aggressive sells</dt><dd>{num(flow.sell_contracts)} contracts</dd><dt>Cumulative delta</dt><dd>{num(flow.cvd_contracts)} contracts</dd><dt>Unclassified</dt><dd>{num(flow.unclassified_contracts)} contracts</dd><dt>Elapsed window</dt><dd>{num(flow.elapsed_seconds)} seconds</dd><dt>Latest event</dt><dd>{time(flow.latest_event_time_utc)}</dd></dl></article>
}

export function OrderFlowPage() {
  const [asset, setAsset] = useState<Asset>('GOLD')
  const result = usePolling<Overview>('/api/market/overview')
  const market = result.data?.markets.find(row => row.asset === asset)
  return <section className="operator-page"><div className="page-toolbar"><div><p className="eyebrow">EXECUTED TRADES / VALIDATED BOOK</p><h2>Order Flow</h2></div><AssetTabs asset={asset} setAsset={setAsset}/></div><PageState error={result.error} loading={!result.data}/>{market && <><div className="cards stats-cards"><article className="engine stat-card"><span className="small-tag">BOOK IMBALANCE</span><div className="metric">{num(market.snapshot?.book.imbalance)}</div><p className="muted">Recorded FAST snapshot · {market.snapshot?.book.available ? 'book available' : 'book unavailable'}</p></article><article className="engine stat-card"><span className="small-tag">ABSORPTION PROXY</span><div className="metric text-metric">{market.snapshot?.book.absorption ?? 'UNAVAILABLE'}</div><p className="muted">Calculated detector evidence, not an exchange field</p></article><article className="engine stat-card"><span className="small-tag">TOP OF BOOK</span><div className="metric text-metric">{usd(market.book.best_bid)} / {usd(market.book.best_ask)}</div><p className="muted">{market.book.state} · {market.book.reason}</p></article></div>{market.snapshot ? <div className="operator-grid"><FlowDetails title="Last 500 executed trades" flow={market.snapshot.order_flow.last_500}/><FlowDetails title="Last 5,000 executed trades" flow={market.snapshot.order_flow.last_5000}/></div> : <div className="panel unavailable-panel"><strong>Order-flow evidence unavailable</strong><p>No FAST feature snapshot is recorded for {market.symbol}; values are not inferred.</p></div>}<article className="panel evidence-panel"><h2>Calculation context</h2><dl className="facts"><dt>Instrument</dt><dd>{market.symbol}</dd><dt>Snapshot state</dt><dd>{market.snapshot_state}</dd><dt>Regime</dt><dd>{market.snapshot?.regime ?? 'UNAVAILABLE'}</dd><dt>ATR</dt><dd>{num(market.snapshot?.volatility.atr)}</dd><dt>VWAP</dt><dd>{num(market.snapshot?.vwap)}</dd><dt>Reconciliation</dt><dd>{market.reconciliation?.state ?? 'NOT RECORDED'} · {market.reconciliation?.detail ?? 'No evidence'}</dd></dl></article></>}</section>
}

function ProviderCard({ entry, provider }: { entry: Entry; provider: 'OPENAI' | 'ANTHROPIC' }) {
  const attempt = entry.review?.attempts.filter(row => row.provider === provider).at(-1)
  const name = provider === 'OPENAI' ? 'GPT' : 'Claude'
  return <article className="panel evidence-panel provider-card"><div className="section-head"><h2>{name}</h2><span className={'tag ' + (attempt?.status === 'SUCCEEDED' ? 'confirmed' : '')}>{attempt?.status ?? 'NO ATTEMPT'}</span></div><dl className="facts"><dt>Requested model</dt><dd>{attempt?.requested_model ?? 'Not recorded'}</dd><dt>Returned model</dt><dd>{attempt?.returned_model ?? 'Not returned'}</dd><dt>Latency</dt><dd>{attempt ? num(attempt.latency_ms) + ' ms' : 'Not measured'}</dd><dt>Completed</dt><dd>{time(attempt?.completed_at_utc)}</dd><dt>Failure</dt><dd>{attempt?.failure_code ?? 'None recorded'}</dd></dl>{attempt?.assessment ? <div className="assessment"><strong>{attempt.assessment.decision} · {attempt.assessment.direction}</strong><p>{attempt.assessment.reason}</p><p className="muted">Targets: {attempt.assessment.supported_target_indices.join(', ') || 'none'} · invalidation agreement: {attempt.assessment.agrees_with_invalidation ? 'yes' : 'no'}</p>{attempt.assessment.counter_evidence.map((value, index) => <p className="muted" key={'counter-' + index}>Counter-evidence: {value}</p>)}{attempt.assessment.data_warnings.map((value, index) => <p className="warn-text" key={'warning-' + index}>Warning: {value}</p>)}</div> : <p className="muted">No valid structured assessment is stored for this provider attempt.</p>}</article>
}

export function AIConsensusPage() {
  const [asset, setAsset] = useState<Asset>('GOLD')
  const candidates = usePolling<Entry[]>('/api/candidates?asset=' + asset + '&limit=50')
  const overview = usePolling<Overview>('/api/market/overview')
  const reviewed = useMemo(() => (candidates.data ?? []).find(row => row.review || row.consensus) ?? (candidates.data ?? [])[0], [candidates.data])
  return <section className="operator-page"><div className="page-toolbar"><div><p className="eyebrow">INDEPENDENT PROVIDERS / REVISION-SCOPED EVIDENCE</p><h2>AI Consensus</h2></div><AssetTabs asset={asset} setAsset={setAsset}/></div><PageState error={candidates.error ?? overview.error} loading={!candidates.data || !overview.data}/>{overview.data && <div className="cards stats-cards"><article className="engine stat-card"><span className="small-tag">DUAL REVIEW</span><div className="metric text-metric">{overview.data.ai_enabled ? 'ENABLED' : 'DISABLED'}</div><p className="muted">Configuration state, not provider connectivity</p></article><article className="engine stat-card"><span className="small-tag">UTC RESERVED CALLS</span><div className="metric">{overview.data.budget.reserved_calls}</div><p className="muted">Admission spend {usd(overview.data.budget.admission_cost_microusd / 1e6)} / {usd(overview.data.daily_ai_budget_microusd / 1e6)}</p></article><article className="engine stat-card"><span className="small-tag">REVIEW QUEUE</span><div className="metric">{Object.values(overview.data.queue.review_jobs).reduce((sum, value) => sum + value, 0)}</div><p className="muted">Stale leases: {overview.data.queue.stale_review_leases}</p></article></div>}{reviewed ? <><article className="panel evidence-panel candidate-summary"><div className="section-head"><h2>{reviewed.candidate.engine} · {reviewed.candidate.direction}</h2><span className="tag">{reviewed.current_lifecycle_state ?? 'UNKNOWN'}</span></div><dl className="facts"><dt>Candidate revision</dt><dd>{reviewed.candidate_revision_id}</dd><dt>Entry / invalidation</dt><dd>{usd(reviewed.candidate.entry)} / {usd(reviewed.candidate.invalidation)}</dd><dt>Targets</dt><dd>{reviewed.candidate.targets.map(usd).join(' / ')}</dd><dt>Observed</dt><dd>{time(reviewed.candidate.observed_at_utc)}</dd><dt>Consensus</dt><dd>{reviewed.consensus?.status ?? reviewed.review?.status ?? 'UNREVIEWED'}</dd></dl><p>{reviewed.consensus?.reason ?? 'No consensus decision is stored for this revision.'}</p></article><div className="operator-grid"><ProviderCard entry={reviewed} provider="OPENAI"/><ProviderCard entry={reviewed} provider="ANTHROPIC"/></div><article className="panel evidence-panel"><h2>Quantitative review evidence</h2>{reviewed.candidate.feature_evidence.map((value, index) => <p className="muted" key={index}>{value}</p>)}</article></> : candidates.data && <div className="panel unavailable-panel"><strong>No candidate or provider review is recorded</strong><p>Provider status, latency and structured evidence will appear only after an eligible event-driven review.</p></div>}</section>
}

export function SettingsPage() {
  const result = usePolling<SafeSettings>('/api/operator/settings')
  const data = result.data
  return <section className="operator-page"><div className="page-toolbar"><div><p className="eyebrow">READ-ONLY / SECRET-SAFE</p><h2>Settings</h2></div><span className="pill muted-pill">LOCAL OPERATOR</span></div><PageState error={result.error} loading={!data}/>{data && <div className="operator-grid"><article className="panel evidence-panel"><h2>Feature gates</h2><dl className="facts">{Object.entries(data.features).map(([key, value]) => <div className="fact-row" key={key}><dt>{label(key)}</dt><dd>{value ? 'ENABLED' : 'DISABLED'}</dd></div>)}</dl><p className="muted">Trading remains hard-disabled. This page cannot change configuration.</p></article><article className="panel evidence-panel"><h2>Provider configuration</h2><dl className="facts"><dt>GPT model</dt><dd>{data.models.openai ?? 'UNCONFIGURED'}</dd><dt>Claude model</dt><dd>{data.models.anthropic ?? 'UNCONFIGURED'}</dd>{Object.entries(data.providers).map(([key, value]) => <div className="fact-row" key={key}><dt>{label(key)}</dt><dd>{value ? 'YES' : 'NO'}</dd></div>)}</dl><p className="muted">Keys are never returned by this endpoint.</p></article><article className="panel evidence-panel"><h2>Budget and deadlines</h2><dl className="facts">{Object.entries(data.limits).map(([key, value]) => <div className="fact-row" key={key}><dt>{label(key)}</dt><dd>{key.includes('microusd') ? usd(value / 1e6) : num(value)}</dd></div>)}</dl></article><article className="panel evidence-panel"><h2>Market-data integrity</h2><dl className="facts">{Object.entries(data.market_data).map(([key, value]) => <div className="fact-row" key={key}><dt>{label(key)}</dt><dd>{num(value)}</dd></div>)}</dl></article><article className="panel evidence-panel"><h2>Risk assumptions</h2><dl className="facts">{Object.entries(data.risk).map(([key, value]) => <div className="fact-row" key={key}><dt>{label(key)}</dt><dd>{value ?? 'UNCONFIGURED'}</dd></div>)}</dl></article><article className="panel evidence-panel"><h2>Notifications</h2><dl className="facts">{Object.entries(data.notifications).map(([key, value]) => <div className="fact-row" key={key}><dt>{label(key)}</dt><dd>{value ? 'YES' : 'NO'}</dd></div>)}</dl><p className="muted">Dashboard-only review does not require Slack.</p></article></div>}</section>
}

export function SystemHealthPage() {
  const health = usePolling<Health>('/api/health')
  const readiness = usePolling<Readiness>('/readyz', 15000, [200, 503])
  const data = health.data
  return <section className="operator-page"><div className="page-toolbar"><div><p className="eyebrow">WORKERS / SOURCES / RECOVERY</p><h2>System Health</h2></div><span className={'pill ' + (readiness.data?.ready ? 'health-ready' : 'health-degraded')}>{readiness.data?.ready ? 'READY' : 'NOT READY'}</span></div><PageState error={health.error ?? readiness.error} loading={!data || !readiness.data}/>{readiness.data && <article className="panel evidence-panel"><h2>Readiness gates</h2><div className="health-grid">{Object.entries(readiness.data.checks).map(([key, value]) => <div className="health-check" key={key}><span className={value ? 'dot-green' : 'dot-amber'}/><div><strong>{label(key)}</strong><small>{value ? 'PASS' : 'NOT READY'}</small></div></div>)}</div></article>}{data && <><div className="cards stats-cards"><article className="engine stat-card"><span className="small-tag">LIVE INGESTION</span><div className="metric text-metric">{data.live_ingestion_enabled ? 'ENABLED' : 'OFF'}</div><p className="muted">Feature flag only; see source evidence below</p></article><article className="engine stat-card"><span className="small-tag">DUAL AI</span><div className="metric text-metric">{data.ai_enabled ? 'ENABLED' : 'OFF'}</div><p className="muted">Alerts {data.alerts_enabled ? 'enabled' : 'disabled'}</p></article><article className="engine stat-card"><span className="small-tag">TRADING</span><div className="metric text-metric">{data.trading_enabled ? 'ENABLED' : 'DISABLED'}</div><p className="muted">Execution endpoints are absent</p></article></div><article className="panel evidence-panel"><div className="section-head"><h2>Source heartbeats</h2><small>{time(data.timestamp_utc)}</small></div><div className="source-table">{data.source_health.map(source => <div key={source.source}><strong>{source.source}</strong><span>{source.state}</span><span>{source.detail}</span><span>{time(source.heartbeat_at_utc)}</span></div>)}</div></article><article className="panel evidence-panel"><h2>Service states</h2><div className="source-table compact-source">{data.services.map(service => <div key={service.service}><strong>{service.service}</strong><span>{service.state}</span><span>{service.detail || 'No detail'}</span><span>{time(service.updated_at)}</span></div>)}</div><p className="muted">{data.warning}</p></article></>}</section>
}

type AlertControl = { enabled: boolean; revision: number }

function BTCAlertControl({ cadence }: { cadence: '5m' | '10m' }) {
  const alertControlUrl = cadence === '5m' ? '/api/reports/btc/alerts' : '/api/reports/btc/10m/alerts'
  const { data, error } = usePolling<AlertControl>(alertControlUrl)
  const [saved, setSaved] = useState<AlertControl | null>(null)
  const [busy, setBusy] = useState(false)
  const [failure, setFailure] = useState('')
  const current = data && saved && saved.revision > data.revision ? saved : data

  async function change(enabled: boolean) {
    setBusy(true)
    setFailure('')
    try {
      const response = await fetch(alertControlUrl, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled }),
      })
      if (!response.ok) throw new Error('HTTP ' + response.status)
      setSaved(await response.json() as AlertControl)
    } catch {
      setFailure('Could not confirm the alert setting. Check the connection and retry.')
    } finally {
      setBusy(false)
    }
  }

  return <div className="btc-alert-control">
    <span role="status">{current ? (current.enabled ? 'Telegram alerts allowed' : 'Telegram alerts stopped') :
      (error ? 'Telegram alert status unavailable' : 'Loading Telegram alert status…')}</span>
    {current && <button type="button" disabled={busy}
      onClick={() => void change(!current.enabled)}>
      {busy ? 'Saving…' : current.enabled ? 'Stop alerts' : 'Start alerts'}
    </button>}
    {failure && <span role="alert">{failure}</span>}
  </div>
}

export function BTCReportsPage() {
  const [cadence, setCadence] = useState<'5m' | '10m'>('5m')
  const fiveHistory = usePolling<BTCReport[]>('/api/reports/btc/history?limit=20')
  const fiveStatus = usePolling<BTCReportStatus>('/api/reports/btc/status?limit=20')
  const tenHistory = usePolling<BTCTenMinuteReport[]>('/api/reports/btc/10m/history?limit=20')
  const tenStatus = usePolling<BTCReportStatus>('/api/reports/btc/10m/status?limit=20')
  const history = cadence === '5m' ? fiveHistory : tenHistory
  const status = cadence === '5m' ? fiveStatus : tenStatus
  const latestFive = cadence === '5m' ? fiveHistory.data?.[0] : undefined
  const latestTen = cadence === '10m' ? tenHistory.data?.[0] : undefined
  const hourly = latestFive?.horizon_coverage?.['1h']
  const fourHour = latestFive?.horizon_coverage?.['4h']
  const coverage = (bias: string, value: typeof hourly, unit: string) => value
    ? `${bias} · ${value.actual_count}/${value.required_count} ${unit} · ${value.state}${value.state === 'FRESH' ? '' : ` · ${value.reason}`}`
    : `${bias} · coverage unavailable in this saved report`
  return <section className="operator-page">
    <div className="page-toolbar"><div><p className="eyebrow">IMMUTABLE / POINT-IN-TIME / OBSERVATION ONLY</p><h2>BTC Reports</h2><div className="tabs compact-tabs"><button className={cadence === '5m' ? 'chosen' : ''} onClick={() => setCadence('5m')}>5 minute</button><button className={cadence === '10m' ? 'chosen' : ''} onClick={() => setCadence('10m')}>10 minute bias</button></div></div><BTCAlertControl key={cadence} cadence={cadence}/></div>
    <PageState error={history.error ?? status.error} loading={!history.data || !status.data}/>
    {status.data && <div className="cards stats-cards"><article className="engine stat-card"><span className="small-tag">RECORDED SLOTS</span><div className="metric">{Object.values(status.data.slots).reduce((sum, value) => sum + value, 0)}</div><p className="muted">Generated {status.data.slots.GENERATED ?? 0} · degraded {status.data.slots.DEGRADED ?? 0} · missed {status.data.slots.MISSED ?? 0}</p></article><article className="engine stat-card"><span className="small-tag">DELIVERY</span><div className="metric text-metric">{status.data.latest?.delivery_status ?? 'UNAVAILABLE'}</div><p className="muted">Queue depth {status.data.queue_depth}{cadence === '5m' ? ` · acknowledgement ${num(status.data.latest?.acknowledgment_latency_seconds)}s` : ''}</p></article><article className="engine stat-card"><span className="small-tag">GENERATION LAG</span><div className="metric">{num(status.data.latest?.generation_lag_seconds)}s</div><p className="muted">Latest scheduled close {time(status.data.latest?.scheduled_close_utc)}{cadence === '10m' ? ` · expected ${time(status.data.last_expected_slot_utc)} · original ${status.data.latest?.current_original_id ?? 'unavailable'}` : ''}</p></article></div>}
    {latestFive && <><article className="panel evidence-panel"><div className="section-head"><h2>{latestFive.display_time_ist} · {latestFive.posture}</h2><span className="tag">{latestFive.status}</span></div><dl className="facts"><dt>5m bias</dt><dd>{latestFive.short_bias}</dd><dt>1–4h context</dt><dd>{coverage(latestFive.medium_bias, hourly, 'closed hourly candles')}</dd><dt>4–24h assessment</dt><dd>{coverage(latestFive.slow_bias, fourHour, 'complete four-hour candles')}</dd><dt>Latest eligible 1h close</dt><dd>{time(hourly?.latest_eligible_close_utc)}</dd><dt>1h fetch attempt / success</dt><dd>{time(hourly?.last_fetch_attempt_utc)} / {time(hourly?.last_fetch_success_utc)}</dd><dt>Latest eligible 4h close</dt><dd>{time(fourHour?.latest_eligible_close_utc)}</dd><dt>4h evidence fetch attempt / success</dt><dd>{time(fourHour?.last_fetch_attempt_utc)} / {time(fourHour?.last_fetch_success_utc)}</dd><dt>Quality</dt><dd>{latestFive.source_quality}</dd><dt>Telegram delivery</dt><dd>{fiveStatus.data?.latest?.delivery_status ?? 'UNAVAILABLE'}</dd><dt>Optional coverage</dt><dd>{Object.entries(latestFive.optional_coverage ?? {}).map(([source, state]) => `${source}=${state}`).join(' · ') || 'Not recorded'}</dd><dt>Agreement</dt><dd>{latestFive.agreement}</dd></dl><pre className="report-text">{latestFive.rendered_text}</pre></article><ReportHistory reports={fiveHistory.data ?? []}/></>}
    {latestTen && <><article className="panel evidence-panel"><div className="section-head"><h2>{latestTen.display_time_ist} · {latestTen.change_classification}</h2><span className="tag">{latestTen.status}</span></div><dl className="facts"><dt>What changed?</dt><dd>{latestTen.what_changed}</dd><dt>Confirmed timeframe</dt><dd>{latestTen.confirmed_timeframe ?? 'NONE'}</dd><dt>Broader bias</dt><dd>{latestTen.broader_bias_answer}</dd><dt>1–4h / 4–24h</dt><dd>{latestTen.medium_bias} / {latestTen.slow_bias}</dd><dt>Material transition</dt><dd>{latestTen.material_bias_transition ? 'YES' : 'NO'}</dd><dt>Narration</dt><dd>{latestTen.narration.source} · {latestTen.narration.status} · {latestTen.narration.reason}</dd><dt>Model / latency</dt><dd>{latestTen.narration.returned_model ?? latestTen.narration.requested_model ?? 'Not used'} · {num(latestTen.narration.latency_ms)} ms</dd><dt>Usage / estimated / actual cost</dt><dd>{num(latestTen.narration.input_tokens)} in · {num(latestTen.narration.output_tokens)} out · {latestTen.narration.estimated_cost_microusd === null ? 'unavailable' : usd(latestTen.narration.estimated_cost_microusd / 1e6)} estimated · {latestTen.narration.actual_cost_microusd === null ? 'unavailable' : usd(latestTen.narration.actual_cost_microusd / 1e6)} actual</dd><dt>Missing comparison</dt><dd>{[tenStatus.data?.latest?.missing_baseline ? 'T-10 baseline' : '', tenStatus.data?.latest?.missing_intermediate ? 'T-5 intermediate' : ''].filter(Boolean).join(' · ') || 'None'}</dd></dl><div className="source-table compact-source">{latestTen.events.map(event => <div key={event.event_id}><strong>{event.timeframe} · {event.event_type}</strong><span>{event.category}</span><span>{event.direction}</span><span>{event.detail}</span></div>)}</div><pre className="report-text">{latestTen.rendered_text}</pre></article><ReportHistory reports={tenHistory.data ?? []}/></>}
    {!latestFive && !latestTen && history.data && <div className="panel unavailable-panel"><strong>No BTC {cadence} report is recorded</strong><p>The selected scheduler is disabled or has not reached an eligible close. No assessment is inferred.</p></div>}
  </section>
}

function ReportHistory({ reports }: { reports: Array<BTCReport | BTCTenMinuteReport> }) {
  return <article className="panel evidence-panel"><h2>Recent immutable reports</h2><div className="source-table compact-source">{reports.map(report => <div key={report.report_id}><strong>{time(report.scheduled_close_utc)}</strong><span>{report.status}</span><span>{report.short_bias} · {report.posture}</span><span>{report.source_quality}</span></div>)}</div></article>
}
