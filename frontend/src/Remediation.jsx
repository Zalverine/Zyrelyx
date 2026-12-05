import { useEffect, useState } from 'react'
import { api } from './api.js'
import { useDemo } from './demo.js'

const STAGES = [
  { id: 'analysis', label: 'Analysis', match: ['queued', 'preparing', 'baseline', 'analysing'], hint: 'instrumented build, re-scan' },
  { id: 'rootcause', label: 'Root cause', match: ['clustering'], hint: 'group by token, file, wrapper' },
  { id: 'remediation', label: 'Remediation', match: ['remediating'], hint: 'computed fixes, model patches' },
  { id: 'verification', label: 'Verification', match: ['verifying'], hint: 'rebuild, re-scan, compare' },
]

const TIER = {
  safe: { label: 'Applied automatically', badge: 'bg-emerald-100 text-emerald-800', blurb: 'Computed fixes that passed verification.' },
  approve: { label: 'Waiting for your approval', badge: 'bg-amber-100 text-amber-900', blurb: 'Verified patches that change words people will hear or page structure.' },
  human: { label: 'Needs a person', badge: 'bg-violet-100 text-violet-800', blurb: 'No verified automatic fix: the explanation says what to do.' },
}

const STATUS = {
  verified: 'bg-emerald-600 text-white',
  partial: 'bg-emerald-100 text-emerald-900',
  rejected: 'bg-red-100 text-red-800',
  proposed: 'bg-slate-200 text-slate-800',
  no_patch: 'bg-slate-100 text-slate-700',
  pending: 'bg-slate-100 text-slate-700',
}

function Badge({ children, className = '' }) {
  return <span className={`inline-block rounded px-2 py-0.5 text-xs font-medium ${className}`}>{children}</span>
}

export function RemediationPanel({ scan }) {
  const [runs, setRuns] = useState([])
  const [repo, setRepo] = useState(scan.repo_url || '')
  const [error, setError] = useState(null)
  const [busy, setBusy] = useState(false)

  const load = () => api.listRemediations(scan.id).then(setRuns).catch(() => {})
  useEffect(() => { load() }, [scan.id])

  async function start() {
    setBusy(true)
    setError(null)
    try {
      await api.startRemediation(scan.id, { repo_url: repo || null })
      await load()
    } catch (e) {
      setError(e.message)
    } finally {
      setBusy(false)
    }
  }

  const latest = runs[0]
  const demo = useDemo()
  return (
    <section aria-labelledby="fix-heading" className="space-y-4 rounded-xl border border-indigo-200 bg-white p-5">
      <div className="flex flex-wrap items-end gap-3">
        <div className="min-w-0 flex-1">
          <h2 id="fix-heading" className="font-semibold">Fix and verify</h2>
          <p className="text-sm text-slate-600">
            Four agents trace each failure to its source line, group them by root cause, write patches and prove them by rebuilding and re-scanning.
          </p>
        </div>
        <label className="text-sm font-medium">
          Source repository
          <input value={repo} onChange={(e) => setRepo(e.target.value)} disabled={demo}
            placeholder={demo ? 'sample (bundled): only option on the demo' : 'sample (bundled) or https://github.com/…'}
            className="mt-1 block w-72 rounded-md border border-slate-300 px-3 py-2 text-sm disabled:bg-slate-50" />
        </label>
        <button onClick={start} disabled={busy || scan.status !== 'done'}
          className="rounded-md bg-indigo-600 px-4 py-2 text-sm font-semibold text-white hover:bg-indigo-700 disabled:opacity-60">
          {busy ? 'Starting…' : latest ? 'Run again' : 'Find root causes and fix'}
        </button>
      </div>
      {error && <p role="alert" className="text-sm text-red-700">{error}</p>}
      {latest && <RunView key={latest.id} id={latest.id} />}
    </section>
  )
}

function RunView({ id }) {
  const [run, setRun] = useState(null)
  const [showLog, setShowLog] = useState(false)

  useEffect(() => {
    let stop = false
    let timer
    const tick = async () => {
      try {
        const r = await api.getRemediation(id)
        if (stop) return
        setRun(r)
        if (!['done', 'failed'].includes(r.stage)) timer = setTimeout(tick, 1500)
      } catch {
        timer = setTimeout(tick, 3000)
      }
    }
    tick()
    return () => { stop = true; clearTimeout(timer) }
  }, [id])

  if (!run) return <p className="text-sm text-slate-600">Loading run…</p>
  const v = run.stats?.verification
  const b = run.stats?.baseline
  const m = run.stats?.model
  const causes = run.root_causes || []
  const byTier = { safe: [], approve: [], human: [] }
  // A root cause another patch also fixes is shown inside that patch's card.
  const mergedInto = {}
  causes.filter((rc) => rc.status === 'merged').forEach((rc) => {
    ;(mergedInto[rc.verification?.merged_into] ||= []).push(rc)
  })
  causes.filter((rc) => rc.status !== 'merged').forEach((rc) => {
    // A patch that failed verification or never existed is a person's job, whatever its tier.
    const tier = ['rejected', 'no_patch'].includes(rc.status) ? 'human' : rc.tier
    ;(byTier[tier] || byTier.human).push(rc)
  })
  const refresh = () => api.getRemediation(id).then(setRun)
  const verified = causes.filter((rc) => ['verified', 'partial'].includes(rc.status)).length
  const rejected = causes.filter((rc) => rc.status === 'rejected').length

  return (
    <div className="space-y-5">
      <Pipeline stage={run.stage} />
      {run.stage === 'failed' && <p role="alert" className="rounded bg-red-50 p-3 text-sm text-red-800">Run failed: {run.error}</p>}

      <div className="grid grid-cols-2 gap-3 md:grid-cols-5">
        <Stat label="Violations" value={v ? `${v.violations_before} → ${v.violations_after}` : b ? b.violations : null}
          hint={v ? 'before → after, measured by re-scan' : 'on the instrumented build'} />
        <Stat label="Traced to source" value={b ? `${Math.round((b.mapped_to_source / Math.max(b.violations, 1)) * 100)}%` : null}
          hint={b ? `${b.mapped_to_source} of ${b.violations}` : null} />
        <Stat label="Root causes" value={causes.length || null} hint={causes.length ? `from ${b?.violations ?? '?'} violations` : null} />
        <Stat label="Patches verified" value={v ? verified : null} hint={v ? `${rejected} rejected · ${v.rounds} build round${v.rounds === 1 ? '' : 's'}` : null} />
        <Stat label="Model calls" value={m ? m.calls : null}
          hint={m ? (m.configured?.length ? `${m.cached} cached · ${m.configured.join(' → ')}` : 'no model key set') : null} />
      </div>

      {run.stage === 'done' && (
        <div className="flex flex-wrap items-center gap-2">
          <PullRequestButton run={run} onDone={refresh} />
          <a className="rounded-md bg-slate-900 px-3 py-2 text-sm font-semibold text-white hover:bg-slate-700" href={api.patchUrl(id)}>
            Download patch (applied + approved)
          </a>
          <a className="rounded-md border border-slate-300 px-3 py-2 text-sm font-medium hover:bg-slate-50" href={api.patchUrl(id, 'verified')}>
            Download every verified patch
          </a>
        </div>
      )}

      {['safe', 'approve', 'human'].map((tier) => byTier[tier].length > 0 && (
        <div key={tier} className="space-y-2">
          <h3 className="text-sm font-semibold">
            {TIER[tier].label} <span className="font-normal text-slate-600">({byTier[tier].length}) · {TIER[tier].blurb}</span>
          </h3>
          <ul className="space-y-2">
            {byTier[tier].map((rc) => <RootCauseCard key={rc.id} rc={rc} also={mergedInto[rc.id] || []} onChange={refresh} />)}
          </ul>
        </div>
      ))}

      <div>
        <button className="text-sm text-indigo-700 underline" onClick={() => setShowLog(!showLog)} aria-expanded={showLog}>
          {showLog ? 'Hide' : 'Show'} agent log ({run.events.length})
        </button>
        {showLog && (
          <ol className="mt-2 space-y-1 rounded bg-slate-900 p-3 font-mono text-xs text-slate-100">
            {run.events.map((e, i) => (
              <li key={i}><span className="text-slate-400">{e.t != null ? `${e.t.toFixed(1)}s` : '–'}</span> <span className="text-indigo-300">{e.stage}</span> {e.msg}</li>
            ))}
          </ol>
        )}
      </div>
    </div>
  )
}

function PullRequestButton({ run, onDone }) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  const pr = run.stats?.pull_request
  const source = run.stats?.source
  if (pr) {
    return (
      <a href={pr.url} target="_blank" rel="noreferrer"
        className="rounded-md bg-emerald-600 px-3 py-2 text-sm font-semibold text-white hover:bg-emerald-700">
        View pull request #{pr.number} ({pr.commits.length} commits)
      </a>
    )
  }
  const github = source?.host === 'github.com'
  async function open() {
    setBusy(true)
    setError(null)
    try { await api.openPullRequest(run.id); await onDone() } catch (e) { setError(e.message) } finally { setBusy(false) }
  }
  return (
    <>
      <button onClick={open} disabled={busy || !github}
        title={github ? 'One commit per accepted root cause' : 'Run against a GitHub repository to open a pull request'}
        className="rounded-md bg-indigo-600 px-3 py-2 text-sm font-semibold text-white hover:bg-indigo-700 disabled:opacity-50">
        {busy ? 'Opening…' : 'Open pull request'}
      </button>
      {error && <span role="alert" className="text-sm text-red-700">{error}</span>}
    </>
  )
}

function Pipeline({ stage }) {
  const idx = STAGES.findIndex((s) => s.match.includes(stage))
  const done = stage === 'done'
  return (
    <ol className="grid grid-cols-2 gap-2 md:grid-cols-4" aria-label="Agent pipeline">
      {STAGES.map((s, i) => {
        const state = done || i < idx ? 'done' : i === idx ? (stage === 'failed' ? 'failed' : 'active') : 'waiting'
        const style = {
          done: 'border-emerald-300 bg-emerald-50',
          active: 'border-indigo-400 bg-indigo-50 ring-2 ring-indigo-200',
          failed: 'border-red-300 bg-red-50',
          waiting: 'border-slate-200 bg-white',
        }[state]
        return (
          <li key={s.id} className={`rounded-lg border p-3 ${style}`} aria-current={state === 'active' ? 'step' : undefined}>
            <div className="text-sm font-semibold">
              {state === 'done' ? '✓ ' : state === 'active' ? '● ' : ''}{s.label} agent
            </div>
            <div className="text-xs text-slate-600">{s.hint}</div>
          </li>
        )
      })}
    </ol>
  )
}

function Stat({ label, value, hint }) {
  return (
    <div className="rounded-lg border border-slate-200 p-3">
      <div className="text-xs font-medium uppercase tracking-wide text-slate-600">{label}</div>
      <div className="mt-1 text-xl font-semibold tabular-nums">{value ?? '–'}</div>
      {hint && <div className="text-xs text-slate-600">{hint}</div>}
    </div>
  )
}

function RootCauseCard({ rc, also = [], onChange }) {
  const [open, setOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  async function decide(decision) {
    setBusy(true)
    try { await api.decide(rc.id, decision); await onChange() } finally { setBusy(false) }
  }
  const ver = rc.verification || {}
  const canDecide = rc.tier === 'approve' && ['verified', 'partial'].includes(rc.status)
  return (
    <li className="rounded-lg border border-slate-200">
      <button onClick={() => setOpen(!open)} aria-expanded={open} className="flex w-full items-start gap-3 px-4 py-3 text-left hover:bg-slate-50">
        <Badge className={STATUS[rc.status] || STATUS.pending}>{rc.status.replace('_', ' ')}</Badge>
        <span className="min-w-0 flex-1">
          <span className="block font-medium">{rc.title}</span>
          <span className="text-xs text-slate-600">
            {rc.finding_count} failure{rc.finding_count === 1 ? '' : 's'} on {rc.page_count} page{rc.page_count === 1 ? '' : 's'} · {rc.rules.join(', ')}
            {ver.before != null && ` · re-scan ${ver.before} → ${ver.after}`}
            {rc.decision === 'approved' && ' · approved'}
            {rc.decision === 'rejected' && ' · rejected by you'}
            {also.length > 0 && ` · also fixes ${also.length} other root cause${also.length > 1 ? 's' : ''}`}
          </span>
        </span>
        <span aria-hidden="true" className="text-slate-500">{open ? '−' : '+'}</span>
      </button>
      {open && (
        <div className="space-y-3 border-t border-slate-100 px-4 py-3 text-sm">
          {rc.explanation && <p>{rc.explanation}</p>}
          {rc.question && <p className="rounded bg-violet-50 p-2 text-violet-900"><b>Question:</b> {rc.question}</p>}
          {ver.reason && <p className="rounded bg-red-50 p-2 text-red-800"><b>Rejected:</b> {ver.reason}</p>}
          {also.length > 0 && (
            <div className="rounded bg-slate-50 p-2 text-xs text-slate-700">
              <b>Also fixes</b> (counted in the re-scan above):
              <ul className="mt-1 list-disc pl-5">
                {also.map((o) => <li key={o.id}>{o.title} · {o.finding_count} failure{o.finding_count === 1 ? '' : 's'}</li>)}
              </ul>
            </div>
          )}
          {rc.locations?.length > 0 && (
            <p className="text-xs text-slate-600">
              Source: {rc.locations.slice(0, 5).map((l) => `${l.src} (×${l.count})`).join(', ')}
            </p>
          )}
          {rc.model && <p className="text-xs text-slate-600">Patch by {rc.model.provider} / {rc.model.model}{rc.model.cached ? ' (cached)' : ''}{rc.model.images ? ` · saw ${rc.model.images} screenshot${rc.model.images > 1 ? 's' : ''}` : ''}</p>}
          {rc.diff && <Diff text={rc.diff} />}
          {!rc.diff && rc.samples?.length > 0 && (
            <div className="space-y-1">
              {rc.samples.slice(0, 3).map((s, i) => (
                <pre key={i} className="overflow-x-auto whitespace-pre-wrap break-all rounded bg-slate-50 p-2 font-mono text-xs">{s.page} · {s.html}</pre>
              ))}
            </div>
          )}
          {canDecide && (
            <div className="flex gap-2">
              <button disabled={busy} onClick={() => decide('approved')} className="rounded bg-emerald-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-emerald-700">Approve patch</button>
              <button disabled={busy} onClick={() => decide('rejected')} className="rounded border border-slate-300 px-3 py-1.5 text-xs font-medium hover:bg-slate-100">Reject</button>
              {rc.decision && <button disabled={busy} onClick={() => decide('reset')} className="text-xs text-slate-600 underline">Undo</button>}
            </div>
          )}
        </div>
      )}
    </li>
  )
}

function Diff({ text }) {
  return (
    <pre className="max-h-80 overflow-auto rounded border border-slate-200 bg-slate-50 p-2 font-mono text-xs leading-5">
      {text.split('\n').map((line, i) => {
        const cls = line.startsWith('+') && !line.startsWith('+++') ? 'bg-emerald-100 text-emerald-900'
          : line.startsWith('-') && !line.startsWith('---') ? 'bg-red-100 text-red-900'
          : line.startsWith('@@') ? 'text-indigo-700' : 'text-slate-700'
        return <div key={i} className={cls}>{line || ' '}</div>
      })}
    </pre>
  )
}
