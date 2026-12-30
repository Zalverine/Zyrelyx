import { useEffect, useRef, useState } from 'react'
import { api } from './api.js'
import { HealthContext, useDemo, useHealth } from './demo.js'
import { ScanDetail } from './ScanDetail.jsx'
import { Card, Icon, Logo, Notice, StatusBadge, hostOf, timeAgo, useHashRoute, usePoll } from './ui.jsx'

export default function App() {
  const route = useHashRoute()
  const scanId = route.startsWith('scans/') ? route.slice(6) : null
  const { data: health } = usePoll(api.health, [], 30000)

  // Name the page after what it shows, and move focus to the new view on navigation. The first
  // view leaves focus alone, so the first Tab reaches the skip link.
  const shown = useRef(scanId)
  useEffect(() => {
    if (!scanId) document.title = 'A11yPilot · Scans'
    if (shown.current === scanId) return
    shown.current = scanId
    document.getElementById('main')?.focus({ preventScroll: true })
    window.scrollTo(0, 0)
  }, [scanId])

  return (
    <HealthContext.Provider value={health}>
    <div className="flex min-h-screen flex-col text-slate-900">
      <a href="#main" onClick={(e) => { e.preventDefault(); document.getElementById('main')?.focus() }}
        className="sr-only z-50 rounded-md bg-white px-3 py-2 text-sm font-semibold text-indigo-700 shadow focus:not-sr-only focus:fixed focus:left-3 focus:top-3">
        Skip to content
      </a>
      <header className="sticky top-0 z-40 border-b border-slate-200/80 bg-white/90 backdrop-blur">
        <div className="mx-auto flex h-16 max-w-6xl items-center justify-between gap-4 px-4 sm:px-6">
          <a href="#/" className="flex items-center gap-2.5 rounded-md text-lg font-bold tracking-tight">
            <Logo />
            <span>A11y<span className="text-indigo-600">Pilot</span></span>
          </a>
          <WorkerPill />
        </div>
      </header>
      <DemoNotice />
      <main id="main" tabIndex={-1} className="mx-auto w-full max-w-6xl flex-1 px-4 py-8 outline-none sm:px-6">
        {scanId ? <ScanDetail key={scanId} id={scanId} /> : <Home />}
      </main>
      <footer className="border-t border-slate-200 bg-white">
        <div className="mx-auto flex max-w-6xl flex-wrap items-center justify-between gap-2 px-4 py-5 text-xs text-slate-600 sm:px-6">
          <p>Automated checks catch a subset of WCAG issues. A clean result is not a claim of full conformance.</p>
          <p>Scans by axe-core in headless Chromium.</p>
        </div>
      </footer>
    </div>
    </HealthContext.Provider>
  )
}

function DemoNotice() {
  const demo = useDemo()
  if (!demo) return null
  return (
    <section aria-label="About this demo" className="border-b border-amber-200 bg-amber-50">
      <p className="mx-auto max-w-6xl px-4 py-2.5 text-sm text-amber-900 sm:px-6">
        <b className="font-semibold">Public demo.</b> Scan any public site, or the bundled shop at{' '}
        <code className="rounded bg-amber-100 px-1">http://sample-site:4173/</code>. Fixes run on the bundled shop only,
        because building a repository runs its code; run A11yPilot yourself to fix your own.
      </p>
    </section>
  )
}

function WorkerPill() {
  const { data, error } = usePoll(api.workers, [], 5000)
  // After a failed request the last answer may be out of date, so it is not shown as current.
  const known = !error && data
  const all = known || []
  // Browser workers crawl pages; the remediator runs the fix agents.
  const workers = all.filter((w) => !w.name.startsWith('remediator@'))
  const busy = workers.filter((w) => w.active > 0).length
  const agents = all.length - workers.length
  const online = workers.length > 0
  return (
    <p className="flex items-center gap-2 rounded-full border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-700"
      title={all.map((w) => w.name).join(', ')}>
      <span aria-hidden="true" className="relative flex h-2 w-2">
        {busy > 0 && <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-emerald-400 opacity-75 motion-reduce:hidden" />}
        <span className={`relative inline-flex h-2 w-2 rounded-full ${online ? 'bg-emerald-500' : 'bg-slate-400'}`} />
      </span>
      <span>
        {known ? `${workers.length} browser worker${workers.length === 1 ? '' : 's'}`
          : error ? 'No connection, retrying…' : 'Checking workers…'}
        {known && <span className="hidden sm:inline"> · {busy} busy</span>}
        {agents > 0 && <span className="hidden md:inline"> · fix agents ready</span>}
      </span>
    </p>
  )
}

const STEPS = [
  { icon: 'search', title: 'Scan', text: 'Parallel browser workers crawl the site and run axe-core, including after opening menus and panels.' },
  { icon: 'wrench', title: 'Fix', text: 'Agents trace failures to their source lines, group them by root cause and write one patch per cause.' },
  { icon: 'shield', title: 'Verify', text: 'Every patch is rebuilt and re-scanned. Only patches that lower the count without new failures are kept.' },
]

function Home() {
  const { data: scans, error, reload } = usePoll(api.listScans, [], 3000)
  return (
    <div className="space-y-10">
      {/* On small screens the form follows the intro, before the three steps. */}
      <div className="grid items-start gap-8 lg:grid-cols-[1fr_400px]">
        <div className="pt-2 lg:col-start-1 lg:row-start-1">
          <p className="text-sm font-semibold text-indigo-700">Accessibility, found and fixed at the source</p>
          <h1 className="mt-2 text-3xl font-bold tracking-tight text-slate-900 sm:text-4xl">
            Scan a site, trace failures to the code, and get verified patches.
          </h1>
          <p className="mt-4 max-w-xl text-base leading-7 text-slate-600">
            A11yPilot finds WCAG failures with real browsers, then fixes them where they start: the shared token, component
            or wrapper that causes hundreds of failures at once.
          </p>
        </div>
        <div className="lg:col-start-2 lg:row-span-2 lg:row-start-1">
          <NewScan onCreated={(s) => { reload(); window.location.hash = `#/scans/${s.id}` }} />
        </div>
        <ol className="grid gap-4 sm:grid-cols-3 lg:col-start-1 lg:row-start-2">
            {STEPS.map((s, i) => (
              <li key={s.title} className="relative rounded-xl border border-slate-200 bg-white p-4 shadow-sm">
                <div className="flex items-center gap-2">
                  <span className="flex h-8 w-8 items-center justify-center rounded-lg bg-indigo-50 text-indigo-700">
                    <Icon name={s.icon} className="h-[18px] w-[18px]" />
                  </span>
                  <h2 className="text-sm font-semibold"><span className="sr-only">Step {i + 1}: </span>{s.title}</h2>
                </div>
                <p className="mt-2 text-xs leading-5 text-slate-600">{s.text}</p>
              </li>
            ))}
        </ol>
      </div>
      <ScanList scans={scans} error={error} />
    </div>
  )
}

function ScanList({ scans, error }) {
  return (
    <Card aria-labelledby="recent-heading">
      <div className="flex items-center justify-between border-b border-slate-100 px-5 py-4">
        <h2 id="recent-heading" className="font-semibold">Recent scans</h2>
        {scans?.length > 0 && <p className="text-xs text-slate-600">{scans.length} scan{scans.length === 1 ? '' : 's'}</p>}
      </div>
      {error && <Notice tone="error" className="m-4">{error.message}</Notice>}
      {scans == null && !error && <p className="px-5 py-6 text-sm text-slate-600">Loading…</p>}
      {scans?.length === 0 && (
        <div className="px-5 py-10 text-center">
          <p className="font-medium">No scans yet</p>
          <p className="mt-1 text-sm text-slate-600">Start one with the form above. The bundled sample shop is filled in for you.</p>
        </div>
      )}
      {scans?.length > 0 && (
        <ul className="divide-y divide-slate-100">
          {scans.map((s) => {
            const pages = s.pages?.done || 0
            return (
              <li key={s.id}>
                <a href={`#/scans/${s.id}`}
                  className="group grid grid-cols-[1fr_auto] items-center gap-x-4 gap-y-1 px-5 py-3.5 hover:bg-slate-50 sm:grid-cols-[1fr_120px_120px_110px_20px]">
                  <span className="min-w-0">
                    <span className="block truncate font-medium text-slate-900 group-hover:text-indigo-700">{s.label || hostOf(s.target_url)}</span>
                    <span className="block truncate text-xs text-slate-600">
                      {s.target_url} · <time dateTime={s.created_at} title={new Date(s.created_at).toLocaleString()}>{timeAgo(s.created_at)}</time>
                    </span>
                  </span>
                  <span className="hidden text-sm tabular-nums text-slate-700 sm:block">
                    {pages} page{pages === 1 ? '' : 's'}
                  </span>
                  <span className="hidden text-sm tabular-nums text-slate-700 sm:block">
                    {s.violations != null ? `${s.violations.toLocaleString()} violation${s.violations === 1 ? '' : 's'}` : ''}
                  </span>
                  <span className="justify-self-end text-right sm:justify-self-start sm:text-left">
                    <StatusBadge status={s.status} />
                    {s.fixed && <span className="mt-1 block text-xs text-slate-600">Fix run finished</span>}
                  </span>
                  <span aria-hidden="true" className="hidden text-slate-400 group-hover:text-indigo-600 sm:block"><Icon name="chevron" /></span>
                </a>
              </li>
            )
          })}
        </ul>
      )}
    </Card>
  )
}

function NewScan({ onCreated }) {
  const demo = useDemo()
  const maxLimit = useHealth()?.max_pages || 300
  const [url, setUrl] = useState('http://sample-site:4173/')
  const [repo, setRepo] = useState('')
  const [maxPages, setMaxPages] = useState(50)
  const [label, setLabel] = useState('')
  const [error, setError] = useState(null)
  const [busy, setBusy] = useState(false)

  async function submit(e) {
    e.preventDefault()
    if (busy) return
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

  const field = 'mt-1.5 block w-full rounded-lg border border-slate-500 bg-white px-3 py-2 text-sm text-slate-900 shadow-sm placeholder:text-slate-500 focus:border-indigo-600 focus:outline-none focus:ring-2 focus:ring-indigo-600 disabled:bg-slate-50 disabled:text-slate-600'
  return (
    <Card as="form" onSubmit={submit} aria-labelledby="new-scan-heading" className="space-y-4 p-6 shadow-md">
      <div>
        <h2 id="new-scan-heading" className="text-lg font-semibold">New scan</h2>
        <p className="mt-0.5 text-sm text-slate-600">Crawls same-origin links up to the page limit.</p>
      </div>
      <label className="block text-sm font-medium">
        Website URL
        <input className={field} type="text" inputMode="url" autoCapitalize="none" autoCorrect="off" spellCheck="false" maxLength="2000"
          value={url} onChange={(e) => setUrl(e.target.value)} required />
      </label>
      <label className="block text-sm font-medium">
        Source repository <span className="font-normal text-slate-600">(optional, for fixes)</span>
        <input className={field} value={repo} onChange={(e) => setRepo(e.target.value)} disabled={demo}
          placeholder={demo ? 'The demo fixes the bundled shop only' : 'https://github.com/you/site'} />
      </label>
      <div className="grid grid-cols-2 gap-3">
        <label className="block text-sm font-medium">
          Max pages
          <input className={field} type="number" required min="1" max={maxLimit} value={maxPages} onChange={(e) => setMaxPages(e.target.value)} />
        </label>
        <label className="block text-sm font-medium">
          Label <span className="font-normal text-slate-600">(optional)</span>
          <input className={field} maxLength="120" value={label} onChange={(e) => setLabel(e.target.value)} placeholder="e.g. Release 2.1" />
        </label>
      </div>
      {error && <p role="alert" className="rounded-lg bg-red-50 px-3 py-2 text-sm text-red-800">{error}</p>}
      <button aria-disabled={busy}
        className="flex w-full items-center justify-center gap-2 rounded-lg bg-indigo-600 px-4 py-2.5 text-sm font-semibold text-white shadow-sm hover:bg-indigo-700 focus:outline-none focus-visible:ring-2 focus-visible:ring-indigo-500 focus-visible:ring-offset-2 aria-disabled:opacity-60">
        <Icon name="search" />
        {busy ? 'Starting…' : 'Start scan'}
      </button>
    </Card>
  )
}
