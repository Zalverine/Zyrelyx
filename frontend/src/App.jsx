import { useEffect, useState, useCallback } from 'react'
import { api } from './api.js'
import { useDemo } from './demo.js'
import { RemediationPanel } from './Remediation.jsx'

const STATUS_STYLES = {
  queued: 'bg-slate-100 text-slate-700',
  crawling: 'bg-blue-100 text-blue-800',
  running: 'bg-blue-100 text-blue-800',
  done: 'bg-emerald-100 text-emerald-800',
  failed: 'bg-red-100 text-red-800',
  cancelled: 'bg-amber-100 text-amber-800',
}

const IMPACT_STYLES = {
  critical: 'bg-red-600 text-white',
  serious: 'bg-orange-500 text-white',
  moderate: 'bg-amber-300 text-amber-950',
  minor: 'bg-slate-300 text-slate-900',
}

function Badge({ children, className = '' }) {
  return <span className={`inline-block rounded px-2 py-0.5 text-xs font-medium ${className}`}>{children}</span>
}

function useHashRoute() {
  const read = () => window.location.hash.replace(/^#\/?/, '')
  const [route, setRoute] = useState(read())
  useEffect(() => {
    const onChange = () => setRoute(read())
    window.addEventListener('hashchange', onChange)
    return () => window.removeEventListener('hashchange', onChange)
  }, [])
  return route
}

function usePoll(fn, deps, intervalMs, active = true) {
  const [data, setData] = useState(null)
  const [error, setError] = useState(null)
  const load = useCallback(async () => {
    try {
      setData(await fn())
      setError(null)
    } catch (e) {
      setError(e.message)
    }
  }, deps) // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    load()
    if (!active) return
    const t = setInterval(load, intervalMs)
    return () => clearInterval(t)
  }, [load, intervalMs, active])
  return { data, error, reload: load }
}

export default function App() {
  const route = useHashRoute()
  const scanId = route.startsWith('scans/') ? route.slice(6) : null
  return (
    <div className="min-h-screen text-slate-900">
      <header className="border-b border-slate-200 bg-white">
        <div className="mx-auto flex h-14 max-w-6xl items-center justify-between px-4">
          <a href="#/" className="text-lg font-bold tracking-tight">
            A11y<span className="text-indigo-600">Pilot</span>
          </a>
          <WorkerPill />
        </div>
      </header>
      <DemoNotice />
      <main className="mx-auto max-w-6xl px-4 py-6">
        {scanId ? <ScanDetail id={scanId} /> : <Home />}
      </main>
    </div>
  )
}

function DemoNotice() {
  const demo = useDemo()
  if (!demo) return null
  return (
    <div className="border-b border-amber-200 bg-amber-50">
      <p className="mx-auto max-w-6xl px-4 py-2 text-sm text-amber-900">
        Public demo. Scan any public site, or the bundled shop at <code>http://sample-site:4173/</code>.
        Fixes run on the bundled shop only, because building a repository runs its code; run A11yPilot
        yourself to fix your own.
      </p>
    </div>
  )
}

function WorkerPill() {
  const { data } = usePoll(api.workers, [], 5000)
  const all = data || []
  // Browser workers crawl pages; the remediator runs the fix agents.
  const workers = all.filter((w) => !w.name.startsWith('remediator@'))
  const busy = workers.filter((w) => w.active > 0).length
  const agents = all.length - workers.length
  return (
    <span className="text-sm text-slate-600" title={all.map((w) => w.name).join(', ')}>
      <span className={`mr-1.5 inline-block h-2 w-2 rounded-full ${workers.length ? 'bg-emerald-500' : 'bg-slate-400'}`} />
      {workers.length} browser worker{workers.length === 1 ? '' : 's'} online · {busy} busy
      {agents > 0 && ' · fix agents ready'}
    </span>
  )
}

function Home() {
  const { data: scans, reload } = usePoll(api.listScans, [], 3000)
  return (
    <div className="grid gap-6 lg:grid-cols-[380px_1fr]">
      <NewScan onCreated={(s) => { reload(); window.location.hash = `#/scans/${s.id}` }} />
      <section className="rounded-xl border border-slate-200 bg-white p-5">
        <h2 className="mb-3 font-semibold">Recent scans</h2>
        {!scans?.length && <p className="text-sm text-slate-600">No scans yet.</p>}
        <ul className="divide-y divide-slate-100">
          {(scans || []).map((s) => (
            <li key={s.id}>
              <a href={`#/scans/${s.id}`} className="flex items-center justify-between gap-3 py-2.5 hover:bg-slate-50">
                <div className="min-w-0">
                  <div className="truncate font-medium">{s.label || s.target_url}</div>
                  <div className="text-xs text-slate-600">
                    {new Date(s.created_at).toLocaleString()} · {s.pages?.done || 0} pages scanned
                  </div>
                </div>
                <Badge className={STATUS_STYLES[s.status]}>{s.status}</Badge>
              </a>
            </li>
          ))}
        </ul>
      </section>
    </div>
  )
}

function NewScan({ onCreated }) {
  const demo = useDemo()
  const [url, setUrl] = useState('http://sample-site:4173/')
  const [repo, setRepo] = useState('')
  const [maxPages, setMaxPages] = useState(50)
  const [label, setLabel] = useState('')
  const [error, setError] = useState(null)
  const [busy, setBusy] = useState(false)

  async function submit(e) {
    e.preventDefault()
    setBusy(true)
    setError(null)
    try {
      const scan = await api.createScan({ url, repo_url: repo || null, max_pages: Number(maxPages), label: label || null })
      onCreated(scan)
    } catch (err) {
      setError(err.message)
    } finally {
      setBusy(false)
    }
  }

  const field = 'mt-1 w-full rounded-md border border-slate-300 px-3 py-2 text-sm focus:border-indigo-500 focus:outline-none focus:ring-2 focus:ring-indigo-200'
  return (
    <form onSubmit={submit} className="space-y-4 rounded-xl border border-slate-200 bg-white p-5">
      <h2 className="font-semibold">New scan</h2>
      <label className="block text-sm font-medium">
        Website URL
        <input className={field} value={url} onChange={(e) => setUrl(e.target.value)} required />
      </label>
      <label className="block text-sm font-medium">
        Source repository <span className="font-normal text-slate-600">(optional, used for fixes)</span>
        <input className={field} value={repo} onChange={(e) => setRepo(e.target.value)} disabled={demo}
          placeholder={demo ? 'The demo fixes the bundled shop only' : 'https://github.com/you/site'} />
      </label>
      <div className="grid grid-cols-2 gap-3">
        <label className="block text-sm font-medium">
          Max pages
          <input className={field} type="number" min="1" max="300" value={maxPages} onChange={(e) => setMaxPages(e.target.value)} />
        </label>
        <label className="block text-sm font-medium">
          Label
          <input className={field} value={label} onChange={(e) => setLabel(e.target.value)} placeholder="4 workers" />
        </label>
      </div>
      {error && <p role="alert" className="text-sm text-red-700">{error}</p>}
      <button disabled={busy} className="w-full rounded-md bg-indigo-600 px-4 py-2 text-sm font-semibold text-white hover:bg-indigo-700 disabled:opacity-60">
        {busy ? 'Starting…' : 'Start scan'}
      </button>
    </form>
  )
}

function Stat({ label, value, hint }) {
  return (
    <div className="rounded-lg border border-slate-200 bg-white p-3">
      <div className="text-xs font-medium uppercase tracking-wide text-slate-600">{label}</div>
      <div className="mt-1 text-2xl font-semibold tabular-nums">{value ?? '–'}</div>
      {hint && <div className="text-xs text-slate-600">{hint}</div>}
    </div>
  )
}

function ScanDetail({ id }) {
  const [live, setLive] = useState(true)
  const { data: scan, error } = usePoll(() => api.getScan(id), [id], 1000, live)
  const { data: groups } = usePoll(() => api.getFindings(id), [id], 3000, live)
  const [tab, setTab] = useState('findings')

  useEffect(() => {
    if (scan && !['queued', 'crawling'].includes(scan.status)) setLive(false)
  }, [scan])

  if (error) return <p className="text-red-700">{error}</p>
  if (!scan) return <p className="text-slate-600">Loading…</p>
  const m = scan.metrics
  const f = scan.findings
  const progress = m.pages_total ? Math.round(((m.pages_done + m.pages_failed) / m.pages_total) * 100) : 0

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <a href="#/" className="text-sm text-indigo-700 hover:underline">← All scans</a>
          <h1 className="mt-1 truncate text-xl font-semibold">{scan.label || scan.target_url}</h1>
          <p className="text-sm text-slate-600">{scan.target_url}{scan.repo_url ? ` · ${scan.repo_url}` : ''}</p>
        </div>
        <div className="flex items-center gap-2">
          <Badge className={STATUS_STYLES[scan.status]}>{scan.status}</Badge>
          {['queued', 'crawling'].includes(scan.status) && (
            <button onClick={() => api.cancelScan(id)} className="rounded border border-slate-300 px-2 py-1 text-xs hover:bg-slate-100">Cancel</button>
          )}
        </div>
      </div>

      <div className="h-2 overflow-hidden rounded-full bg-slate-200" role="progressbar" aria-label="Crawl progress" aria-valuenow={progress} aria-valuemin="0" aria-valuemax="100">
        <div className="h-full bg-indigo-600 transition-all" style={{ width: `${progress}%` }} />
      </div>

      <section aria-label="Crawl metrics" className="grid grid-cols-2 gap-3 md:grid-cols-4 lg:grid-cols-6">
        <Stat label="Pages" value={`${m.pages_done}/${m.pages_total}`} hint={`${m.pages_running} running · ${m.pages_queued} queued`} />
        <Stat label="Elapsed" value={m.elapsed_s != null ? `${m.elapsed_s}s` : null} />
        <Stat label="Throughput" value={m.pages_per_s} hint="pages per second" />
        <Stat label="Avg page" value={m.avg_page_ms != null ? `${m.avg_page_ms} ms` : null} hint={m.p95_page_ms ? `p95 ${m.p95_page_ms} ms` : 'load + scan'} />
        <Stat label="Queue wait" value={m.avg_queue_wait_ms != null ? `${m.avg_queue_wait_ms} ms` : null} hint="avg before a worker picks up" />
        <Stat label="Retried" value={m.retried_pages} hint={`${m.pages_failed} failed`} />
      </section>

      <section aria-label="Findings summary" className="grid grid-cols-2 gap-3 md:grid-cols-4">
        <Stat label="Violations" value={f.violations} hint={`${f.rules} distinct rules`} />
        <Stat label="Critical / serious" value={`${f.by_impact.critical || 0} / ${f.by_impact.serious || 0}`} />
        <Stat label="Only after interaction" value={f.interaction_only} hint="found after opening menus or panels" />
        <Stat label="Needs human review" value={f.needs_review} hint="automation could not decide" />
      </section>

      <WorkerBars workers={m.workers} total={m.pages_done} />

      {scan.status === 'done' && <RemediationPanel scan={scan} />}

      <div className="flex gap-1 border-b border-slate-200" role="tablist">
        {['findings', 'pages'].map((t) => (
          <button key={t} role="tab" aria-selected={tab === t} onClick={() => setTab(t)}
            className={`-mb-px border-b-2 px-3 py-2 text-sm font-medium capitalize ${tab === t ? 'border-indigo-600 text-indigo-700' : 'border-transparent text-slate-600 hover:text-slate-900'}`}>
            {t}
          </button>
        ))}
      </div>
      {tab === 'findings' ? <Findings groups={groups || []} /> : <Pages pages={scan.pages} />}

      <p className="text-xs text-slate-600">
        Automated checks catch a subset of WCAG issues. A clean result here is not a claim of full WCAG conformance.
      </p>
    </div>
  )
}

function WorkerBars({ workers, total }) {
  if (!workers?.length) return null
  return (
    <section className="rounded-xl border border-slate-200 bg-white p-4">
      <h2 className="mb-2 text-sm font-semibold">Pages per worker</h2>
      <ul className="space-y-1.5">
        {workers.map((w) => (
          <li key={w.name} className="grid grid-cols-[160px_1fr_40px] items-center gap-3 text-sm">
            <span className="truncate font-mono text-xs">{w.name}</span>
            <span className="h-3 rounded bg-slate-100">
              <span className="block h-3 rounded bg-indigo-500" style={{ width: `${(w.pages / Math.max(total, 1)) * 100}%` }} />
            </span>
            <span className="text-right tabular-nums">{w.pages}</span>
          </li>
        ))}
      </ul>
    </section>
  )
}

function Findings({ groups }) {
  const [open, setOpen] = useState(null)
  if (!groups.length) return <p className="text-sm text-slate-600">No findings yet.</p>
  return (
    <ul className="space-y-2">
      {groups.map((g) => {
        const key = `${g.kind}:${g.rule_id}`
        const isOpen = open === key
        return (
          <li key={key} className="rounded-lg border border-slate-200 bg-white">
            <button onClick={() => setOpen(isOpen ? null : key)} aria-expanded={isOpen}
              className="flex w-full items-center gap-3 px-4 py-3 text-left hover:bg-slate-50">
              <Badge className={g.kind === 'review' ? 'bg-violet-100 text-violet-800' : IMPACT_STYLES[g.impact] || 'bg-slate-200'}>
                {g.kind === 'review' ? 'review' : g.impact}
              </Badge>
              <span className="min-w-0 flex-1">
                <span className="block truncate font-medium">{g.help}</span>
                <span className="text-xs text-slate-600">
                  {g.rule_id} · {g.count} elements on {g.pages} pages
                  {g.interaction_only ? ` · ${g.interaction_only} only after interaction` : ''}
                  {g.wcag.length ? ` · WCAG ${g.wcag.join(', ')}` : ''}
                </span>
              </span>
              <span aria-hidden="true" className="text-slate-500">{isOpen ? '−' : '+'}</span>
            </button>
            {isOpen && (
              <div className="space-y-2 border-t border-slate-100 px-4 py-3">
                {g.help_url && <a className="text-sm text-indigo-700 underline" href={g.help_url} target="_blank" rel="noreferrer">Rule documentation</a>}
                {g.instances.map((inst, i) => (
                  <div key={i} className="rounded bg-slate-50 p-2 text-xs">
                    <div className="mb-1 text-slate-600">
                      {new URL(inst.page).pathname} · <code>{inst.target.join(' ')}</code>
                      {inst.state === 'interaction' && <Badge className="ml-2 bg-sky-100 text-sky-800">after interaction</Badge>}
                    </div>
                    <pre className="overflow-x-auto whitespace-pre-wrap break-all font-mono text-slate-800">{inst.html}</pre>
                  </div>
                ))}
                {g.count > g.instances.length && <p className="text-xs text-slate-600">Showing {g.instances.length} of {g.count}.</p>}
              </div>
            )}
          </li>
        )
      })}
    </ul>
  )
}

function Pages({ pages }) {
  return (
    <div className="overflow-x-auto rounded-lg border border-slate-200 bg-white">
      <table className="w-full text-sm">
        <thead className="bg-slate-50 text-left text-xs uppercase tracking-wide text-slate-600">
          <tr>
            <th className="px-3 py-2">Page</th>
            <th className="px-3 py-2">Status</th>
            <th className="px-3 py-2">Worker</th>
            <th className="px-3 py-2 text-right">Time</th>
            <th className="px-3 py-2 text-right">Violations</th>
            <th className="px-3 py-2 text-right">Attempts</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-slate-100">
          {pages.map((p) => (
            <tr key={p.id}>
              <td className="max-w-xs truncate px-3 py-2" title={p.error || p.url}>{new URL(p.url).pathname}</td>
              <td className="px-3 py-2"><Badge className={STATUS_STYLES[p.status]}>{p.status}</Badge></td>
              <td className="px-3 py-2 font-mono text-xs">{p.worker || '–'}</td>
              <td className="px-3 py-2 text-right tabular-nums">{p.duration_ms != null ? `${p.duration_ms} ms` : '–'}</td>
              <td className="px-3 py-2 text-right tabular-nums">{p.violations}</td>
              <td className={`px-3 py-2 text-right tabular-nums ${p.attempts > 1 ? 'font-semibold text-amber-700' : ''}`}>{p.attempts}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}
