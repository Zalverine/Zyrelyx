import { useEffect, useMemo, useRef, useState } from 'react'
import { api } from './api.js'
import { RemediationPanel } from './Remediation.jsx'
import {
  Badge, Card, IMPACT, IMPACT_KEYS, Icon, Notice, STATUS, Stat, StatusBadge, pathOf, seconds, usePoll, wcagLabel,
} from './ui.jsx'

// What a screen reader hears as a scan moves on. It changes with the status, not with every page.
function announcement(scan) {
  if (scan.status === 'done') {
    const n = scan.findings.violations
    return `Scan finished: ${n.toLocaleString()} violation${n === 1 ? '' : 's'} found.`
  }
  return { queued: 'Scan waiting for a browser worker.', crawling: 'Scan running.', failed: 'Scan failed.', cancelled: 'Scan cancelled.' }[scan.status] || ''
}

export function ScanDetail({ id }) {
  const [live, setLive] = useState(true)
  const { data: scan, error } = usePoll(() => api.getScan(id), [id], 1000, live)
  const { data: groups } = usePoll(() => api.getFindings(id), [id], 3000, live)

  useEffect(() => {
    if (scan && !['queued', 'crawling'].includes(scan.status)) setLive(false)
  }, [scan])
  useEffect(() => {
    if (scan) document.title = `A11yPilot · ${scan.label || scan.target_url}`
  }, [scan?.label, scan?.target_url])

  // The Cancel button goes away once the scan has stopped, so focus moves to the content first.
  const cancel = () => api.cancelScan(id)
    .then(() => document.getElementById('main')?.focus({ preventScroll: true })).catch(() => {})

  if (error && !scan) {
    return (
      <div className="space-y-4">
        <h1 className="text-2xl font-bold tracking-tight">Scan not available</h1>
        <Notice tone="error">{error.status === 404 ? 'This scan does not exist. It may have been removed.' : error.message}</Notice>
        <a href="#/" className="inline-flex items-center gap-1.5 rounded text-sm font-medium text-indigo-700 hover:underline"><Icon name="arrowLeft" /> All scans</a>
      </div>
    )
  }
  if (!scan) return <p className="text-slate-600">Loading scan…</p>

  return (
    <div className="space-y-6">
      <ScanHeader scan={scan} onCancel={cancel} />
      {error && <Notice>Updates have paused: {error.message} Showing the last known state.</Notice>}
      {scan.status === 'failed' && (
        <Notice tone="error">
          <b className="font-semibold">No page could be scanned, so there is no result.</b> {scan.error && `Reason: ${scan.error}.`}
        </Notice>
      )}
      {/* A failed scan read nothing: a big "0 violations" would look like a clean result. */}
      {scan.status !== 'failed' && (
        <div className="grid gap-6 lg:grid-cols-[1fr_320px]">
          <FindingsSummary findings={scan.findings} groups={groups} />
          <CrawlPerformance m={scan.metrics} />
        </div>
      )}
      {scan.status === 'done' && <RemediationPanel scan={scan} />}
      <Results scan={scan} groups={groups} />
      {/* Last, because the first child would push the visible content down. */}
      <p role="status" className="sr-only">{announcement(scan)}</p>
    </div>
  )
}

function ScanHeader({ scan, onCancel }) {
  const m = scan.metrics
  const active = ['queued', 'crawling'].includes(scan.status)
  const settled = m.pages_done + m.pages_failed
  const progress = m.pages_total ? Math.round((settled / m.pages_total) * 100) : 0
  return (
    <div>
      <a href="#/" className="inline-flex items-center gap-1.5 rounded text-sm font-medium text-indigo-700 hover:text-indigo-900 hover:underline">
        <Icon name="arrowLeft" /> All scans
      </a>
      <div className="mt-3 flex flex-wrap items-start justify-between gap-4">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-3">
            <h1 className="truncate text-2xl font-bold tracking-tight">{scan.label || scan.target_url}</h1>
            <StatusBadge status={scan.status} />
          </div>
          <p className="mt-1 flex flex-wrap gap-x-3 text-sm text-slate-600">
            <span className="min-w-0 [overflow-wrap:anywhere]">{scan.target_url}</span>
            {scan.repo_url && <span className="min-w-0 [overflow-wrap:anywhere]">Repository: {scan.repo_url}</span>}
            {scan.created_at && <span>Started {new Date(scan.created_at).toLocaleString()}</span>}
          </p>
        </div>
        {active && scan.can_change && (
          <button onClick={onCancel}
            className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-sm font-medium text-slate-700 shadow-sm hover:bg-slate-50">
            Cancel scan
          </button>
        )}
      </div>
      {active && (
        <div className="mt-5">
          <div className="mb-1.5 flex justify-between text-xs text-slate-600">
            <span>
              {scan.status === 'queued' ? 'Waiting for a free browser worker. Scans take turns, so yours starts shortly.'
                : `${STATUS[scan.status]?.label}: ${settled} of ${m.pages_total} pages`}
            </span>
            <span className="tabular-nums">{progress}%</span>
          </div>
          <div className="h-2 overflow-hidden rounded-full bg-slate-200" role="progressbar" aria-label="Crawl progress"
            aria-valuenow={progress} aria-valuemin="0" aria-valuemax="100">
            <div className="h-full rounded-full bg-indigo-600 transition-all motion-reduce:transition-none" style={{ width: `${progress}%` }} />
          </div>
        </div>
      )}
    </div>
  )
}

function FindingsSummary({ findings: f, groups }) {
  const total = f.violations
  const counts = IMPACT_KEYS.map((k) => [k, f.by_impact[k] || 0]).filter(([, n]) => n > 0)
  return (
    <Card aria-labelledby="summary-heading" className="p-6">
      <h2 id="summary-heading" className="text-sm font-semibold text-slate-700">Findings</h2>
      <div className="mt-3 flex flex-wrap items-end gap-x-8 gap-y-2">
        <p>
          <span className="block text-4xl font-bold tabular-nums tracking-tight">{total.toLocaleString()}</span>
          <span className="text-sm text-slate-600">violations across {f.rules} rule{f.rules === 1 ? '' : 's'}</span>
        </p>
      </div>
      {total > 0 && (
        <>
          <div className="mt-5 flex h-3 overflow-hidden rounded-full bg-slate-100" aria-hidden="true">
            {counts.map(([k, n]) => (
              <span key={k} className={`${IMPACT[k].bar} h-full border-r-2 border-white last:border-r-0`} style={{ width: `${(n / total) * 100}%` }} />
            ))}
          </div>
          <ul className="mt-3 flex flex-wrap gap-x-5 gap-y-1 text-sm" aria-label="Violations by impact">
            {counts.map(([k, n]) => (
              <li key={k} className="flex items-center gap-2">
                <span aria-hidden="true" className={`h-2.5 w-2.5 rounded-sm ${IMPACT[k].bar}`} />
                <span className="text-slate-700">{IMPACT[k].label}</span>
                <span className="font-semibold tabular-nums">{n.toLocaleString()}</span>
              </li>
            ))}
          </ul>
        </>
      )}
      <TopRules groups={groups} />
      <dl className="mt-6 grid grid-cols-2 gap-4 border-t border-slate-100 pt-5">
        <Stat icon="cursor" iconTint="bg-sky-50 text-sky-700" label="Only after interaction"
          value={f.interaction_only.toLocaleString()} hint="Found after opening menus or panels" />
        <Stat icon="user" iconTint="bg-violet-50 text-violet-700" label="Needs human review"
          value={f.needs_review.toLocaleString()} hint="Automation could not decide" />
      </dl>
    </Card>
  )
}

// The rules behind the most failing elements: where a fix pays off most.
function TopRules({ groups }) {
  const top = (groups || []).filter((g) => g.kind === 'violation').sort((a, b) => b.count - a.count).slice(0, 4)
  if (!top.length) return null
  const max = top[0].count
  return (
    <div className="mt-6 border-t border-slate-100 pt-5">
      <h3 className="text-xs font-medium text-slate-600">Rules with the most failing elements</h3>
      <ol className="mt-3 space-y-2.5">
        {top.map((g) => (
          <li key={g.rule_id} className="grid grid-cols-[minmax(0,1fr)_56px] items-center gap-3 text-sm">
            <span className="min-w-0">
              <span className="block truncate text-slate-800">{g.help}</span>
              <span className="mt-1 block h-1.5 rounded-full bg-slate-100">
                <span className={`block h-1.5 rounded-full ${(IMPACT[g.impact] || IMPACT.minor).bar}`} style={{ width: `${(g.count / max) * 100}%` }} />
              </span>
            </span>
            <span className="text-right font-semibold tabular-nums">{g.count.toLocaleString()}</span>
          </li>
        ))}
      </ol>
    </div>
  )
}

function CrawlPerformance({ m }) {
  const max = Math.max(...(m.workers || []).map((w) => w.pages), 1)
  return (
    <Card aria-labelledby="perf-heading" className="p-6">
      <h2 id="perf-heading" className="flex items-center gap-2 text-sm font-semibold text-slate-700">
        <Icon name="cpu" className="h-4 w-4 text-slate-500" /> Crawl
      </h2>
      <dl className="mt-4 grid grid-cols-2 gap-x-4 gap-y-4">
        <Stat label="Pages" value={`${m.pages_done}/${m.pages_total}`}
          hint={m.pages_running || m.pages_queued ? `${m.pages_running} running · ${m.pages_queued} queued` : `${m.pages_failed} failed · ${m.retried_pages} retried`} />
        <Stat label="Elapsed" value={seconds(m.elapsed_s)} />
        <Stat label="Throughput" value={m.pages_per_s} hint="pages per second" />
        <Stat label="Avg page" value={m.avg_page_ms != null ? `${m.avg_page_ms.toLocaleString()} ms` : null}
          hint={m.p95_page_ms ? `p95 ${m.p95_page_ms.toLocaleString()} ms` : 'load + scan'} />
        <Stat label="Queue wait" value={m.avg_queue_wait_ms != null ? `${m.avg_queue_wait_ms.toLocaleString()} ms` : null} hint="avg before pickup" />
        <Stat label="Workers" value={m.workers?.length || 0} hint="that scanned pages" />
      </dl>
      {m.workers?.length > 0 && (
        <div className="mt-5 border-t border-slate-100 pt-4">
          <h3 className="text-xs font-medium text-slate-600">Pages per worker</h3>
          <ul className="mt-2 space-y-1.5">
            {m.workers.map((w) => (
              <li key={w.name} className="grid grid-cols-[1fr_24px] items-center gap-2 text-xs">
                <span className="min-w-0">
                  <span className="block truncate font-mono text-[11px] text-slate-600">{w.name.replace(/^worker@/, '')}</span>
                  <span className="mt-0.5 block h-1.5 rounded-full bg-slate-100">
                    <span className="block h-1.5 rounded-full bg-indigo-500" style={{ width: `${(w.pages / max) * 100}%` }} />
                  </span>
                </span>
                <span className="text-right font-medium tabular-nums">{w.pages}</span>
              </li>
            ))}
          </ul>
        </div>
      )}
    </Card>
  )
}

// Accessible tabs: arrow keys move between tabs, each tab controls one panel.
function Results({ scan, groups }) {
  const [tab, setTab] = useState('findings')
  const refs = { findings: useRef(null), pages: useRef(null) }
  const tabs = [
    { id: 'findings', label: 'Findings', count: groups?.length },
    { id: 'pages', label: 'Pages', count: scan.pages.length },
  ]
  function onKey(e) {
    if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(e.key)) return
    e.preventDefault()
    const i = tabs.findIndex((t) => t.id === tab)
    const next = e.key === 'Home' ? 0 : e.key === 'End' ? tabs.length - 1 : (i + (e.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length
    setTab(tabs[next].id)
    refs[tabs[next].id].current?.focus()
  }
  return (
    <Card aria-label="Scan results" className="overflow-hidden">
      <div role="tablist" aria-label="Scan results" onKeyDown={onKey} className="flex gap-1 border-b border-slate-200 px-4">
        {tabs.map((t) => (
          <button key={t.id} ref={refs[t.id]} id={`tab-${t.id}`} role="tab" aria-selected={tab === t.id} aria-controls={`panel-${t.id}`}
            tabIndex={tab === t.id ? 0 : -1} onClick={() => setTab(t.id)}
            className={`-mb-px flex items-center gap-2 border-b-2 focus-visible:-outline-offset-2 px-3 py-3.5 text-sm font-medium ${tab === t.id ? 'border-indigo-600 text-indigo-700' : 'border-transparent text-slate-600 hover:text-slate-900'}`}>
            {t.label}
            {t.count != null && <span className={`rounded-full px-2 py-0.5 text-xs tabular-nums ${tab === t.id ? 'bg-indigo-50 text-indigo-700' : 'bg-slate-100 text-slate-700'}`}>{t.count}</span>}
          </button>
        ))}
      </div>
      <div id={`panel-${tab}`} role="tabpanel" aria-labelledby={`tab-${tab}`} className="p-4 sm:p-5">
        {tab === 'findings' ? <Findings groups={groups || []} status={scan.status} /> : <Pages pages={scan.pages} />}
      </div>
    </Card>
  )
}

function Findings({ groups, status }) {
  const [open, setOpen] = useState(null)
  const [filter, setFilter] = useState('all')
  const [query, setQuery] = useState('')
  const keyOf = (g) => (g.kind === 'review' ? 'review' : g.impact)
  const counts = useMemo(() => {
    const c = {}
    groups.forEach((g) => { c[keyOf(g)] = (c[keyOf(g)] || 0) + g.count })
    return c
  }, [groups])
  if (!groups.length) return <p className="py-6 text-center text-sm text-slate-600">{{
    done: 'The automated checks found no failures on the scanned pages.',
    failed: 'No page could be read. The Pages tab shows the error for each one.',
    cancelled: 'The scan was cancelled before it found anything.',
  }[status] || 'No findings yet.'}</p>

  const q = query.trim().toLowerCase()
  const shown = groups.filter((g) => (filter === 'all' || keyOf(g) === filter)
    && (!q || g.help.toLowerCase().includes(q) || g.rule_id.includes(q)))
  const filters = ['all', ...IMPACT_KEYS, 'review'].filter((k) => k === 'all' || counts[k])

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div role="group" aria-label="Filter by impact" className="flex flex-wrap gap-1.5">
          {filters.map((k) => (
            <button key={k} aria-pressed={filter === k} onClick={() => setFilter(k)}
              className={`rounded-full px-3 py-1 text-xs font-medium ring-1 ring-inset ${filter === k ? 'bg-slate-900 text-white ring-slate-900' : 'bg-white text-slate-700 ring-slate-300 hover:bg-slate-50'}`}>
              {k === 'all' ? 'All' : IMPACT[k].label}
              <span className="ml-1.5 tabular-nums opacity-80">{k === 'all' ? groups.reduce((n, g) => n + g.count, 0).toLocaleString() : counts[k].toLocaleString()}</span>
            </button>
          ))}
        </div>
        <label className="relative block w-full sm:w-64">
          <span className="sr-only">Search rules</span>
          <span className="pointer-events-none absolute inset-y-0 left-2.5 flex items-center text-slate-500"><Icon name="search" /></span>
          <input type="search" value={query} onChange={(e) => setQuery(e.target.value)} placeholder="Search rules"
            className="w-full rounded-lg border border-slate-500 py-1.5 pl-8 pr-3 text-sm placeholder:text-slate-500 focus:border-indigo-600 focus:outline-none focus:ring-2 focus:ring-indigo-600" />
        </label>
      </div>
      {!shown.length && <p className="py-6 text-center text-sm text-slate-600">No rules match.</p>}
      <ul className="space-y-2">
        {shown.map((g) => {
          const key = `${g.kind}:${g.rule_id}`
          return <FindingGroup key={key} g={g} impact={keyOf(g)} open={open === key} onToggle={() => setOpen(open === key ? null : key)} />
        })}
      </ul>
    </div>
  )
}

function FindingGroup({ g, impact, open, onToggle }) {
  const [all, setAll] = useState(false)
  const style = IMPACT[impact] || IMPACT.minor
  const instances = all ? g.instances : g.instances.slice(0, 5)
  const panel = `finding-${g.kind}-${g.rule_id}`
  return (
    <li className="overflow-hidden rounded-xl border border-slate-200">
      <button onClick={onToggle} aria-expanded={open} aria-controls={panel}
        className="flex w-full items-center gap-4 px-4 py-3 text-left focus-visible:-outline-offset-2 hover:bg-slate-50">
        <span aria-hidden="true" className={`h-9 w-1 shrink-0 rounded-full ${style.bar}`} />
        <span className="min-w-0 flex-1">
          <span className="flex flex-wrap items-center gap-2">
            <span className="font-medium text-slate-900">{g.help}</span>
            <Badge className={style.badge}>{style.label}</Badge>
          </span>
          <span className="mt-0.5 block text-xs text-slate-600">
            <code className="font-mono">{g.rule_id}</code> · {g.pages} page{g.pages === 1 ? '' : 's'}
            {g.interaction_only ? ` · ${g.interaction_only} after interaction` : ''}
            {g.wcag.length ? ` · ${g.wcag.map(wcagLabel).join(', ')}` : ''}
          </span>
        </span>
        <span className="text-right">
          <span className="block text-lg font-semibold tabular-nums">{g.count.toLocaleString()}</span>
          <span className="block text-xs text-slate-600">element{g.count === 1 ? '' : 's'}</span>
        </span>
        <span aria-hidden="true" className={`text-slate-500 transition-transform motion-reduce:transition-none ${open ? 'rotate-90' : ''}`}><Icon name="chevron" /></span>
      </button>
      {open && (
        <div id={panel} className="space-y-2 border-t border-slate-100 bg-slate-50/60 px-4 py-3">
          {g.help_url && (
            <a className="inline-flex items-center gap-1 text-sm font-medium text-indigo-700 underline underline-offset-2 hover:text-indigo-900"
              href={g.help_url} target="_blank" rel="noreferrer">
              How to fix this rule<span className="sr-only"> (opens in a new tab)</span> <Icon name="external" className="h-3.5 w-3.5" />
            </a>
          )}
          <ul className="space-y-2">
            {instances.map((inst, i) => (
              <li key={i} className="rounded-lg border border-slate-200 bg-white p-3 text-xs">
                <div className="mb-1.5 flex flex-wrap items-center gap-2 text-slate-600">
                  <span className="font-medium text-slate-800">{pathOf(inst.page)}</span>
                  <code className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[11px] text-slate-700">{inst.target.join(' ')}</code>
                  {inst.state === 'interaction' && <Badge className="bg-sky-50 text-sky-800 ring-sky-200">after interaction</Badge>}
                </div>
                <pre className="overflow-x-auto whitespace-pre-wrap break-all font-mono text-slate-800">{inst.html}</pre>
              </li>
            ))}
          </ul>
          <div className="flex flex-wrap items-center gap-3 text-xs text-slate-600">
            {g.instances.length > 5 && (
              <button onClick={() => setAll(!all)} className="font-medium text-indigo-700 underline underline-offset-2 hover:text-indigo-900">
                {all ? 'Show fewer' : `Show ${g.instances.length - 5} more`}
              </button>
            )}
            {g.count > g.instances.length && <span>The first {g.instances.length} of {g.count.toLocaleString()} are stored for display.</span>}
          </div>
        </div>
      )}
    </li>
  )
}

function Pages({ pages }) {
  return (
    <div tabIndex={0} role="region" aria-label="Pages of this scan" className="focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-600 -mx-4 overflow-x-auto sm:-mx-5">
      <table className="w-full text-sm">
        <caption className="sr-only">Pages scanned</caption>
        <thead className="border-b border-slate-200 text-left text-xs text-slate-600">
          <tr>
            <th scope="col" className="px-4 py-2 font-medium sm:px-5">Page</th>
            <th scope="col" className="px-3 py-2 font-medium">Status</th>
            <th scope="col" className="px-3 py-2 font-medium">Worker</th>
            <th scope="col" className="px-3 py-2 text-right font-medium">Time</th>
            <th scope="col" className="px-3 py-2 text-right font-medium">Violations</th>
            <th scope="col" className="px-4 py-2 text-right font-medium sm:px-5">Attempts</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-slate-100">
          {pages.map((p) => (
            <tr key={p.id} className="hover:bg-slate-50">
              <td className="max-w-xs px-4 py-2.5 sm:px-5">
                <span className="block truncate font-medium" title={p.url}>{pathOf(p.url)}</span>
                {p.title && <span className="block truncate text-xs text-slate-600">{p.title}</span>}
                {p.error && <span className={`block text-xs ${p.status === 'done' ? 'text-slate-600' : 'text-red-700'}`}>{p.error}</span>}
              </td>
              <td className="px-3 py-2.5"><StatusBadge status={p.status} /></td>
              <td className="px-3 py-2.5 font-mono text-xs text-slate-600">{p.worker?.replace(/^worker@/, '') || '–'}</td>
              <td className="px-3 py-2.5 text-right tabular-nums">{p.duration_ms != null ? `${p.duration_ms.toLocaleString()} ms` : '–'}</td>
              <td className="px-3 py-2.5 text-right font-medium tabular-nums">{p.violations}</td>
              <td className={`px-4 py-2.5 text-right tabular-nums sm:px-5 ${p.attempts > 1 ? 'font-semibold text-amber-800' : ''}`}>{p.attempts}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}
