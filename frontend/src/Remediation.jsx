import { useEffect, useRef, useState } from 'react'
import { api } from './api.js'
import { useDemo, useHealth } from './demo.js'
import { Badge, Icon, Notice, Stat } from './ui.jsx'

const STAGES = [
  { id: 'analysis', label: 'Analysis', match: ['queued', 'preparing', 'baseline', 'analysing'], hint: 'instrumented build, re-scan' },
  { id: 'rootcause', label: 'Root cause', match: ['clustering'], hint: 'group by token, file, wrapper' },
  { id: 'remediation', label: 'Remediation', match: ['remediating'], hint: 'computed fixes, model patches' },
  { id: 'verification', label: 'Verification', match: ['verifying'], hint: 'rebuild, re-scan, compare' },
]

const TIER = {
  safe: { label: 'Applied automatically', icon: 'check', tint: 'bg-emerald-50 text-emerald-700', blurb: 'Computed fixes that passed verification.' },
  approve: { label: 'Waiting for your approval', icon: 'user', tint: 'bg-amber-50 text-amber-800', blurb: 'Verified patches that change words people will hear or page structure.' },
  human: { label: 'Needs a person', icon: 'doc', tint: 'bg-violet-50 text-violet-700', blurb: 'No verified automatic fix: the explanation says what to do.' },
}

// The same groups in a run that has not finished, when nothing has been verified.
const PLANNED = {
  safe: { label: 'Computed fixes', blurb: 'Applied automatically if they pass verification.' },
  approve: { label: 'Fixes for the model to write', blurb: 'They will wait for your approval if they pass verification.' },
  human: { label: 'Needs a person', blurb: 'No automatic fix so far.' },
}

const STATUS = {
  verified: 'bg-emerald-700 text-white ring-emerald-700',
  partial: 'bg-emerald-50 text-emerald-800 ring-emerald-200',
  rejected: 'bg-red-50 text-red-800 ring-red-200',
  proposed: 'bg-slate-100 text-slate-800 ring-slate-300',
  no_patch: 'bg-slate-100 text-slate-700 ring-slate-200',
  pending: 'bg-slate-100 text-slate-700 ring-slate-200',
}

// What a missing or failing AI key means for a fix run. Computed fixes never need the model.
const COMPUTED = 'Fixes that are computed (contrast colours, page language) still run and are verified.'
const AI_PROBLEM = {
  no_key: `No AI key is set on this server, so patches that need the model are not written. ${COMPUTED}`,
  bad_key: `The AI provider rejected this server's key, so patches that need the model are not written. ${COMPUTED}`,
  quota: `The free AI quota for today is used up. ${COMPUTED} Answers already received are reused.`,
  busy: `The free AI models were busy a moment ago, so some patches may be missing. ${COMPUTED} Running again later fills the gaps.`,
}

// While a request runs, buttons are aria-disabled, not disabled: a disabled button loses keyboard focus.
const btnPrimary = 'inline-flex items-center justify-center gap-2 rounded-lg bg-indigo-600 px-4 py-2 text-sm font-semibold text-white shadow-sm hover:bg-indigo-700 disabled:opacity-60 aria-disabled:opacity-60'
const btnSecondary = 'inline-flex items-center justify-center gap-2 rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-sm font-medium text-slate-800 shadow-sm hover:bg-slate-50'

export function RemediationPanel({ scan }) {
  const [runs, setRuns] = useState([])
  const [repo, setRepo] = useState(scan.repo_url || '')
  const [error, setError] = useState(null)
  const [busy, setBusy] = useState(false)

  const load = () => api.listRemediations(scan.id).then(setRuns).catch(() => {})
  useEffect(() => { load() }, [scan.id])

  async function start() {
    if (busy) return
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
  const ai = useHealth()?.ai?.state
  // The demo fixes the bundled shop only, so for any other site there is nothing to start.
  const unavailable = demo && !scan.is_sample
  return (
    <section aria-labelledby="fix-heading" className="overflow-hidden rounded-2xl border border-indigo-200 bg-white shadow-sm">
      <div className="flex flex-wrap items-end gap-4 border-b border-indigo-100 bg-gradient-to-r from-indigo-50 to-white px-6 py-5">
        <div className="flex min-w-0 grow basis-full gap-3 md:basis-0">
          <span className="flex h-10 w-10 shrink-0 items-center justify-center rounded-xl bg-indigo-600 text-white shadow-sm"><Icon name="shield" className="h-5 w-5" /></span>
          <div className="min-w-0">
            <h2 id="fix-heading" className="text-lg font-semibold">Fix and verify</h2>
            <p className="max-w-2xl text-sm text-slate-600">
              Four agents trace failures to their source lines, group them by root cause, write patches and prove them by rebuilding and re-scanning.
            </p>
          </div>
        </div>
        {!unavailable && <label className="w-full text-sm font-medium sm:w-72">
          Source repository
          <input value={repo} onChange={(e) => setRepo(e.target.value)} disabled={demo}
            placeholder={demo ? 'The demo fixes the bundled shop' : 'sample (bundled) or https://github.com/…'}
            className="mt-1.5 block w-full rounded-lg border border-slate-500 bg-white px-3 py-2 text-sm shadow-sm placeholder:text-slate-500 focus:border-indigo-600 focus:outline-none focus:ring-2 focus:ring-indigo-600 disabled:bg-slate-50" />
        </label>}
        {!unavailable && <button onClick={start} disabled={scan.status !== 'done'} aria-disabled={busy} className={btnPrimary}>
          {busy ? 'Starting…' : latest ? 'Run again' : 'Find root causes and fix'}
        </button>}
      </div>
      {!latest && !unavailable && AI_PROBLEM[ai] && <Notice className="mx-6 mt-4">{AI_PROBLEM[ai]}</Notice>}
      {error && <p role="alert" className="mx-6 mt-4 rounded-lg bg-red-50 px-3 py-2 text-sm text-red-800">{error}</p>}
      {unavailable && (
        <p className="px-6 py-5 text-sm leading-6 text-slate-700">
          Fixing needs a site's source code, and building it runs that code, so this public demo fixes only the bundled shop.
          To see the fix loop, <a href="#/" className="font-medium text-indigo-700 underline underline-offset-2">start a scan</a> of{' '}
          <code className="rounded bg-slate-100 px-1">http://sample-site:4173/</code>.
        </p>
      )}
      {!latest && !error && !unavailable && (
        <p className="px-6 py-5 text-sm text-slate-600">No fix run yet for this scan.</p>
      )}
      {latest && <div className="p-6"><RunView key={latest.id} id={latest.id} /></div>}
    </section>
  )
}

// What a screen reader hears as a fix run moves from agent to agent.
function announcement(run) {
  if (run.stage === 'failed') return 'Fix run failed.'
  const v = run.stats?.verification
  if (run.stage === 'done') return v ? `Fix run finished: violations went from ${v.violations_before} to ${v.violations_after}.` : 'Fix run finished.'
  const agent = run.stage !== 'queued' && STAGES.find((s) => s.match.includes(run.stage))
  return agent ? `${agent.label} agent running.` : ''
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
  const finished = ['done', 'failed'].includes(run.stage)
  const hasVerified = causes.some((rc) => ['verified', 'partial'].includes(rc.status))
  const hasAccepted = causes.some((rc) => ['verified', 'partial'].includes(rc.status) && ['auto', 'approved'].includes(rc.decision))
  const verified = causes.filter((rc) => ['verified', 'partial'].includes(rc.status)).length
  const rejected = causes.filter((rc) => rc.status === 'rejected').length

  return (
    <div className="space-y-6">
      <Pipeline stage={run.stage} lastStage={run.events.findLast((e) => e.stage !== 'failed')?.stage} />
      {run.stage === 'queued' && <p role="status" className="text-sm text-slate-700">Waiting for the fix worker, which handles one run at a time.{run.ahead > 0 && ` ${run.ahead} run${run.ahead === 1 ? ' is' : 's are'} ahead of yours.`} This page updates by itself.</p>}
      {run.stage === 'failed' && <Notice tone="error"><b className="font-semibold">Run failed.</b> <span className="break-words">{run.error}</span></Notice>}
      {m && AI_PROBLEM[m.problem || (m.configured?.length ? null : 'no_key')] && (
        <Notice>{AI_PROBLEM[m.problem || 'no_key']}</Notice>
      )}

      <div className="grid gap-5 md:grid-cols-[minmax(0,1.1fr)_minmax(0,2fr)]">
        <BeforeAfter v={v} b={b} finished={finished} />
        <dl className="grid grid-cols-2 content-center gap-x-4 gap-y-5 rounded-xl border border-slate-200 p-5 sm:grid-cols-4">
        <Stat label="Traced to source" value={b ? `${Math.round((b.mapped_to_source / Math.max(b.violations, 1)) * 100)}%` : null}
          hint={b ? `${b.mapped_to_source} of ${b.violations}` : null} />
        <Stat label="Root causes" value={causes.length || null} hint={causes.length ? `from ${b?.violations ?? '?'} violations` : null} />
        <Stat label="Patches verified" value={v ? verified : null} hint={v ? `${rejected} rejected · ${v.rounds} build round${v.rounds === 1 ? '' : 's'}` : null} />
        <Stat label="Model calls" value={m ? m.calls : null}
          hint={m ? (m.configured?.length ? `${m.cached} cached · ${m.configured.join(' → ')}` : 'no model key set') : null} />
        </dl>
      </div>

      {run.stage === 'done' && (
        <div className="flex flex-wrap items-center gap-2">
          {hasAccepted && <a className="inline-flex items-center gap-2 rounded-lg bg-slate-900 px-3.5 py-2 text-sm font-semibold text-white shadow-sm hover:bg-slate-700" href={api.patchUrl(id)}>
            <Icon name="download" /> Download patch (applied + approved)
          </a>}
          {hasVerified && <a className={btnSecondary} href={api.patchUrl(id, 'verified')}>
            <Icon name="download" /> Download every verified patch
          </a>}
          {!hasVerified && <p className="text-sm text-slate-700">No patch passed verification in this run, so there is nothing to download.</p>}
          {hasVerified && <PullRequestButton run={run} canOpen={hasAccepted} onDone={refresh} />}
        </div>
      )}

      {['safe', 'approve', 'human'].map((tier) => byTier[tier].length > 0 && (
        <div key={tier} className="space-y-3">
          <div className="flex items-center gap-3">
            <span className={`flex h-8 w-8 items-center justify-center rounded-lg ${TIER[tier].tint}`}><Icon name={TIER[tier].icon} /></span>
            <div>
              <h3 className="text-sm font-semibold">{(run.stage === 'done' ? TIER : PLANNED)[tier].label} <span className="font-normal text-slate-600">({byTier[tier].length})</span></h3>
              <p className="text-xs text-slate-600">{(run.stage === 'done' ? TIER : PLANNED)[tier].blurb}</p>
            </div>
          </div>
          {tier === 'approve' && !run.can_change && (
            <Notice>
              Another visitor started this run, so only they can approve or reject its patches.
              To try it yourself, <a href="#/" className="font-medium underline underline-offset-2">start your own scan</a> or press Run again.
            </Notice>
          )}
          <TierList causes={byTier[tier]} mergedInto={mergedInto} canChange={run.can_change && !run.stats?.pull_request} onChange={refresh} />
        </div>
      ))}

      <div>
        <button className="text-sm font-medium text-indigo-700 underline underline-offset-2 hover:text-indigo-900" onClick={() => setShowLog(!showLog)} aria-expanded={showLog}>
          {showLog ? 'Hide' : 'Show'} agent log ({run.events.length})
        </button>
        {showLog && (
          <ol tabIndex={0} aria-label="Agent log" className="focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-600 mt-2 max-h-96 space-y-1 overflow-auto rounded-xl bg-slate-900 p-4 font-mono text-xs leading-5 text-slate-100">
            {run.events.map((e, i) => (
              <li key={i}><span className="text-slate-400">{e.t != null ? `${e.t.toFixed(1)}s` : '–'}</span> <span className="text-indigo-300">{e.stage}</span> {e.msg}</li>
            ))}
          </ol>
        )}
      </div>
      <p role="status" className="sr-only">{announcement(run)}</p>
    </div>
  )
}

// Long lists show the first few causes, largest first, with a button for the rest.
function TierList({ causes, mergedInto, canChange, onChange }) {
  const [all, setAll] = useState(false)
  const LIMIT = 5
  const shown = all ? causes : causes.slice(0, LIMIT)
  return (
    <>
      <ul className="space-y-2">
        {shown.map((rc) => <RootCauseCard key={rc.id} rc={rc} also={mergedInto[rc.id] || []} canChange={canChange} onChange={onChange} />)}
      </ul>
      {causes.length > LIMIT && (
        <button onClick={() => setAll(!all)} aria-expanded={all} className={btnSecondary}>
          {all ? 'Show fewer' : `Show all ${causes.length}`}
        </button>
      )}
    </>
  )
}

function PullRequestButton({ run, canOpen, onDone }) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  const demo = useDemo()
  const pr = run.stats?.pull_request
  const source = run.stats?.source
  if (pr) {
    return (
      <>
        <a href={pr.url} target="_blank" rel="noreferrer"
          className="inline-flex items-center gap-2 rounded-lg bg-emerald-700 px-3.5 py-2 text-sm font-semibold text-white shadow-sm hover:bg-emerald-800">
          View pull request #{pr.number} ({pr.commits.length} commit{pr.commits.length === 1 ? '' : 's'})
        </a>
        {pr.left_out?.length > 0 && (
          <span className="text-sm text-slate-700">
            Left out, because {pr.left_out.length === 1 ? 'it builds' : 'they build'} on a patch you did not approve: {pr.left_out.join('; ')}.
          </span>
        )}
        <span className="basis-full text-xs text-slate-600">Approvals are closed now that the pull request is open. Make further changes on its branch.</span>
      </>
    )
  }
  if (demo) return <p className="text-xs text-slate-600">Pull requests are off on this public demo.</p>
  const github = source?.host === 'github.com'
  if (!github) {
    return <p className="text-xs text-slate-600">Run against a GitHub repository to open a pull request.</p>
  }
  if (!canOpen) {
    return <p className="text-xs text-slate-600">Approve at least one patch below to open a pull request.</p>
  }
  async function open() {
    if (busy) return
    setBusy(true)
    setError(null)
    try { await api.openPullRequest(run.id); await onDone() } catch (e) { setError(e.message) } finally { setBusy(false) }
  }
  return (
    <>
      <button onClick={open} aria-disabled={busy} title="One commit per accepted root cause"
        className={btnPrimary}>
        <Icon name="code" /> {busy ? 'Opening…' : 'Open pull request'}
      </button>
      {error && <span role="alert" className="text-sm text-red-800">{error}</span>}
    </>
  )
}

function Pipeline({ stage, lastStage }) {
  // A failed run shows where it stopped.
  const at = stage === 'failed' ? lastStage || 'queued' : stage
  const idx = STAGES.findIndex((s) => s.match.includes(at))
  const done = stage === 'done'
  return (
    <ol className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4" aria-label="Agent pipeline">
      {STAGES.map((s, i) => {
        const state = done || i < idx ? 'done' : i === idx ? (stage === 'failed' ? 'failed' : stage === 'queued' ? 'waiting' : 'active') : 'waiting'
        const box = {
          done: 'border-emerald-200 bg-emerald-50/60',
          active: 'border-indigo-300 bg-indigo-50 ring-2 ring-indigo-200',
          failed: 'border-red-200 bg-red-50',
          waiting: 'border-slate-200 bg-white',
        }[state]
        const dot = {
          done: 'bg-emerald-700 text-white',
          active: 'bg-indigo-600 text-white',
          failed: 'bg-red-700 text-white',
          waiting: 'bg-slate-100 text-slate-700',
        }[state]
        const word = { done: 'done', active: 'running', failed: 'failed', waiting: 'waiting' }[state]
        return (
          <li key={s.id} className={`flex items-start gap-3 rounded-xl border p-3 ${box}`} aria-current={state === 'active' ? 'step' : undefined}>
            <span aria-hidden="true" className={`flex h-7 w-7 shrink-0 items-center justify-center rounded-full text-xs font-bold ${dot}`}>
              {state === 'done' ? <Icon name="check" className="h-4 w-4" /> : state === 'active' ? <span className="h-2 w-2 animate-pulse rounded-full bg-white motion-reduce:animate-none" /> : i + 1}
            </span>
            <span className="min-w-0">
              <span className="block text-sm font-semibold">{s.label} agent<span className="sr-only">: {word}</span></span>
              <span className="block text-xs text-slate-600">{s.hint}</span>
            </span>
          </li>
        )
      })}
    </ol>
  )
}

// Before and after counts from the verification re-scan; nothing here is estimated.
function BeforeAfter({ v, b, finished }) {
  if (!v) {
    return (
      <div className="rounded-xl border border-slate-200 p-5">
        <p className="text-xs font-medium text-slate-600">Violations on the instrumented build</p>
        <p className="mt-1 text-3xl font-bold tabular-nums">{b ? b.violations.toLocaleString() : '–'}</p>
        <p className="mt-1 text-xs text-slate-600">{finished ? 'No patched build was scanned in this run.' : 'The after count appears once verification re-scans the patched build.'}</p>
      </div>
    )
  }
  const before = v.violations_before
  const after = v.violations_after
  const pct = before ? Math.round(((before - after) / before) * 100) : 0
  return (
    <div className="rounded-xl border border-emerald-200 bg-gradient-to-br from-emerald-50 to-white p-5">
      <p className="text-xs font-medium text-slate-700">Violations, measured by re-scan</p>
      <p className="mt-1 flex items-baseline gap-2 tabular-nums">
        <span className="text-2xl font-semibold text-slate-600"><span className="sr-only">from </span>{before.toLocaleString()}</span>
        <Icon name="arrowRight" className="h-5 w-5 self-center text-slate-500" />
        <span className="text-4xl font-bold tracking-tight text-slate-900"><span className="sr-only">to </span>{after.toLocaleString()}</span>
      </p>
      {before > 0 && (
        <>
          <p className="mt-1 text-sm font-semibold text-emerald-800">{pct}% fewer</p>
          <div className="mt-3 space-y-1.5" aria-hidden="true">
            <div className="h-2 rounded-full bg-slate-300" />
            <div className="h-2 rounded-full bg-emerald-600" style={{ width: `${Math.max((after / before) * 100, after ? 1 : 0)}%` }} />
          </div>
        </>
      )}
    </div>
  )
}

function RootCauseCard({ rc, also = [], canChange, onChange }) {
  const [open, setOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  const header = useRef(null)
  async function decide(decision) {
    if (busy) return
    if (decision === 'reset') header.current?.focus() // the Undo button is about to go away
    setBusy(true)
    setError(null)
    try { await api.decide(rc.id, decision); await onChange() } catch (e) { setError(e.message) } finally { setBusy(false) }
  }
  const ver = rc.verification || {}
  const canDecide = canChange && rc.tier === 'approve' && ['verified', 'partial'].includes(rc.status)
  return (
    <li className="overflow-hidden rounded-xl border border-slate-200">
      <button ref={header} onClick={() => setOpen(!open)} aria-expanded={open} className="flex w-full items-start gap-3 px-4 py-3 text-left focus-visible:-outline-offset-2 hover:bg-slate-50">
        <Badge className={STATUS[rc.status] || STATUS.pending}>{rc.status.replace('_', ' ')}</Badge>
        <span className="min-w-0 flex-1">
          <span className="block font-medium [overflow-wrap:anywhere]">{rc.title}</span>
          <span className="text-xs text-slate-600">
            {rc.finding_count} failure{rc.finding_count === 1 ? '' : 's'} on {rc.page_count} page{rc.page_count === 1 ? '' : 's'} · {rc.rules.join(', ')}
            {ver.before != null && ` · re-scan ${ver.before} → ${ver.after}`}
            {rc.decision === 'approved' && ' · approved'}
            {rc.decision === 'rejected' && ' · rejected by you'}
            {also.length > 0 && ` · also fixes ${also.length} other root cause${also.length > 1 ? 's' : ''}`}
          </span>
        </span>
        <span aria-hidden="true" className={`mt-0.5 text-slate-500 transition-transform motion-reduce:transition-none ${open ? 'rotate-90' : ''}`}><Icon name="chevron" /></span>
      </button>
      {open && (
        <div className="space-y-3 border-t border-slate-100 bg-slate-50/50 px-4 py-4 text-sm">
          {rc.explanation && <p className="leading-6 text-slate-800">{rc.explanation}</p>}
          {rc.question && <p className="rounded-lg bg-violet-50 p-3 text-violet-900"><b>Question:</b> {rc.question}</p>}
          {ver.reason && <p className="rounded-lg bg-red-50 p-3 text-red-800"><b>Rejected:</b> {ver.reason}</p>}
          {also.length > 0 && (
            <div className="rounded-lg border border-slate-200 bg-white p-3 text-xs text-slate-700">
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
                <pre key={i} className="overflow-x-auto whitespace-pre-wrap break-all rounded-lg border border-slate-200 bg-white p-2 font-mono text-xs">{s.page} · {s.html}</pre>
              ))}
            </div>
          )}
          {error && <p role="alert" className="text-sm text-red-800">{error}</p>}
          {canDecide && (
            <div className="flex gap-2">
              <button aria-disabled={busy} aria-pressed={rc.decision === 'approved'} onClick={() => decide('approved')} className="rounded-lg bg-emerald-700 px-3 py-1.5 text-xs font-semibold text-white shadow-sm hover:bg-emerald-800">Approve patch</button>
              <button aria-disabled={busy} aria-pressed={rc.decision === 'rejected'} onClick={() => decide('rejected')} className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium hover:bg-slate-100">Reject</button>
              {rc.decision && <button aria-disabled={busy} onClick={() => decide('reset')} className="text-xs text-slate-600 underline">Undo</button>}
            </div>
          )}
        </div>
      )}
    </li>
  )
}

function Diff({ text }) {
  return (
    // Focusable, because it scrolls: without that the keyboard cannot reach the cut-off part.
    <pre tabIndex={0} role="group" aria-label="Patch" className="focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-600 max-h-80 overflow-auto rounded-lg border border-slate-200 bg-white py-2 font-mono text-xs leading-5">
      {text.split('\n').map((line, i) => {
        const cls = line.startsWith('+') && !line.startsWith('+++') ? 'bg-emerald-100 text-emerald-900'
          : line.startsWith('-') && !line.startsWith('---') ? 'bg-red-100 text-red-900'
          : line.startsWith('@@') ? 'text-indigo-700' : 'text-slate-700'
        return <div key={i} className={`px-3 ${cls}`}>{line || ' '}</div>
      })}
    </pre>
  )
}
