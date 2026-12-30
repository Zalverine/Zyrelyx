import { createRoot } from 'react-dom/client'
import scan from '../../bench/model-runs/run4-scan.json'
import run from '../../bench/model-runs/run4.json'
import { HealthContext } from '../src/demo.js'
import { RunView } from '../src/Remediation.jsx'
import { CrawlPerformance, FindingsSummary } from '../src/ScanDetail.jsx'
import { Logo } from '../src/ui.jsx'
import '../src/index.css'

const REPO = 'https://github.com/Zalverine/Zyrelyx'
const LIVE = 'https://zalver.tailf6df42.ts.net'
const COMMIT = '640a747'

const day = new Date(run.created_at).toLocaleDateString('en-GB', { day: 'numeric', month: 'long', year: 'numeric', timeZone: 'UTC' })
const link = 'font-medium text-indigo-700 underline underline-offset-2 hover:text-indigo-900'
const pages = run.stats.verification.pages

function Recorded() {
  return (
    <HealthContext.Provider value={{ recorded: true }}>
      <div className="flex min-h-screen flex-col text-slate-900 [overflow-wrap:anywhere]">
        <header>
          <div className="border-b border-slate-200 bg-white">
            <div className="mx-auto flex max-w-6xl flex-wrap items-center justify-between gap-x-6 gap-y-2 px-4 py-4 sm:px-6">
              <p className="flex items-center gap-2.5 text-lg font-bold tracking-tight">
                <Logo /> <span>A11y<span className="text-indigo-600">Pilot</span></span>
              </p>
              <nav aria-label="Project links" className="flex flex-wrap gap-x-5 gap-y-1 text-sm">
                <a className={link} href={LIVE}>Live demo</a>
                <a className={link} href={REPO}>Source code</a>
                <a className={link} href={`${REPO}/blob/main/ARCHITECTURE.md`}>Architecture</a>
              </nav>
            </div>
          </div>
        </header>
        <main className="mx-auto w-full max-w-6xl flex-1 space-y-6 px-4 py-8 sm:px-6">
          <section aria-labelledby="title" className="rounded-2xl border border-amber-300 bg-amber-50 p-6 text-amber-950">
            <h1 id="title" className="text-2xl font-bold tracking-tight">Recorded run, {day}</h1>
            <p className="mt-2 max-w-3xl leading-7">
              This is a saved, read-only copy of a real A11yPilot run, kept here in case the{' '}
              <a className="font-medium underline underline-offset-2" href={LIVE}>live demo</a> is offline. Nothing on this
              page is running. To start a scan yourself, use the live demo.
            </p>
            <p className="mt-2 max-w-3xl text-sm leading-6">
              The site is BrightCart, a shop built with accessibility mistakes on purpose. The code was at commit{' '}
              <code className="rounded bg-amber-100 px-1">{COMMIT}</code>, and later versions may give other results. The
              model also answers differently each time:{' '}
              <a className="font-medium underline underline-offset-2" href={`${REPO}#real-model-runs`}>all four recorded runs</a>{' '}
              are in the README.
            </p>
          </section>

          <section aria-labelledby="scan-heading" className="space-y-4">
            <div>
              <h2 id="scan-heading" className="text-lg font-semibold">1. Scan of {scan.metrics.pages_total} pages</h2>
              <p className="text-sm text-slate-600">Browser workers crawled the shop and ran axe-core on every page. Only these totals were saved.</p>
            </div>
            <div className="grid items-start gap-6 lg:grid-cols-[1fr_320px]">
              <FindingsSummary findings={scan.findings} groups={null} />
              <CrawlPerformance m={scan.metrics} />
            </div>
          </section>

          <section aria-labelledby="fix-heading" className="overflow-hidden rounded-2xl border border-indigo-200 bg-white shadow-sm">
            <div className="border-b border-indigo-100 bg-gradient-to-r from-indigo-50 to-white px-6 py-5">
              <h2 id="fix-heading" className="text-lg font-semibold">2. Fix and verify on {pages} of those pages</h2>
              <p className="mt-1 max-w-3xl text-sm leading-6 text-slate-600">
                The agents worked on {pages} representative pages, at most 3 per page template, so the counts here are lower
                than in the scan. The after count has every verified patch applied, including those that wait for a person.
                Open a root cause to see its source lines, its patch and the re-scan result.
              </p>
            </div>
            <div className="p-4 sm:p-6"><RunView id={run.id} /></div>
          </section>
        </main>
        <footer className="border-t border-slate-200 bg-white">
          <div className="mx-auto max-w-6xl space-y-1 px-4 py-5 text-xs text-slate-600 sm:px-6">
            <p>
              Data: <a className={link} href={`${REPO}/blob/main/bench/model-runs/run4.json`}>run4.json</a> and{' '}
              <a className={link} href={`${REPO}/blob/main/bench/model-runs/run4-scan.json`}>run4-scan.json</a>, as the API returned them.
            </p>
            <p>Automated checks catch a subset of WCAG issues. A clean result is not a claim of full conformance.</p>
          </div>
        </footer>
      </div>
    </HealthContext.Provider>
  )
}

createRoot(document.getElementById('root')).render(<Recorded />)
