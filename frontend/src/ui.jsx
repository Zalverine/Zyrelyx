import { useCallback, useEffect, useState } from 'react'

// Shared building blocks for the dashboard. Every colour pair here meets WCAG AA
// contrast for small text, because the dashboard is checked with axe like any other site.

export const STATUS = {
  queued: { label: 'Queued', cls: 'bg-slate-100 text-slate-700 ring-slate-200', dot: 'bg-slate-400' },
  crawling: { label: 'Crawling', cls: 'bg-sky-50 text-sky-800 ring-sky-200', dot: 'bg-sky-500 animate-pulse' },
  running: { label: 'Running', cls: 'bg-sky-50 text-sky-800 ring-sky-200', dot: 'bg-sky-500 animate-pulse' },
  done: { label: 'Done', cls: 'bg-emerald-50 text-emerald-800 ring-emerald-200', dot: 'bg-emerald-500' },
  failed: { label: 'Failed', cls: 'bg-red-50 text-red-800 ring-red-200', dot: 'bg-red-500' },
  cancelled: { label: 'Cancelled', cls: 'bg-amber-50 text-amber-900 ring-amber-200', dot: 'bg-amber-500' },
}

// Impact colours: a solid swatch for bars and a tinted badge for text.
export const IMPACT = {
  critical: { label: 'Critical', bar: 'bg-red-600', badge: 'bg-red-50 text-red-800 ring-red-200' },
  serious: { label: 'Serious', bar: 'bg-orange-500', badge: 'bg-orange-50 text-orange-800 ring-orange-200' },
  moderate: { label: 'Moderate', bar: 'bg-amber-400', badge: 'bg-amber-50 text-amber-900 ring-amber-200' },
  minor: { label: 'Minor', bar: 'bg-slate-400', badge: 'bg-slate-100 text-slate-700 ring-slate-200' },
  review: { label: 'Review', bar: 'bg-violet-500', badge: 'bg-violet-50 text-violet-800 ring-violet-200' },
}
export const IMPACT_KEYS = ['critical', 'serious', 'moderate', 'minor']

export function Badge({ children, className = '' }) {
  return (
    <span className={`inline-flex items-center gap-1.5 whitespace-nowrap rounded-full px-2.5 py-0.5 text-xs font-medium ring-1 ring-inset ${className}`}>
      {children}
    </span>
  )
}

const NOTICE = {
  error: 'border-red-200 bg-red-50 text-red-900',
  warn: 'border-amber-200 bg-amber-50 text-amber-900',
}

export function Notice({ tone = 'warn', className = '', children }) {
  return (
    <div role={tone === 'error' ? 'alert' : 'note'} className={`rounded-lg border px-4 py-3 text-sm leading-6 ${NOTICE[tone]} ${className}`}>
      {children}
    </div>
  )
}

export function StatusBadge({ status }) {
  const s = STATUS[status] || STATUS.queued
  return (
    <Badge className={s.cls}>
      <span aria-hidden="true" className={`h-1.5 w-1.5 rounded-full ${s.dot}`} />
      {s.label}
    </Badge>
  )
}

export function Card({ as: Tag = 'section', className = '', children, ...rest }) {
  return (
    <Tag className={`rounded-2xl border border-slate-200 bg-white shadow-sm ${className}`} {...rest}>
      {children}
    </Tag>
  )
}

// One term/value pair; render inside a <dl>. An optional icon sits in a tinted square at the left.
export function Stat({ label, value, hint, emphasis = false, icon, iconTint = 'bg-slate-100 text-slate-700' }) {
  return (
    <div className={`min-w-0 ${icon ? 'relative pl-11' : ''}`}>
      {icon && (
        <span aria-hidden="true" className={`absolute left-0 top-0.5 flex h-8 w-8 items-center justify-center rounded-lg ${iconTint}`}>
          <Icon name={icon} />
        </span>
      )}
      <dt className="text-xs font-medium text-slate-600">{label}</dt>
      <dd className={`mt-1 font-semibold tabular-nums tracking-tight text-slate-900 ${emphasis ? 'text-3xl' : 'text-xl'}`}>{value ?? '–'}</dd>
      {hint && <dd className="mt-0.5 text-xs text-slate-600">{hint}</dd>}
    </div>
  )
}

// axe tags such as "wcag143" and "wcag2aa" turned into "1.4.3" and "WCAG 2.0 AA".
export function wcagLabel(tag) {
  const level = tag.match(/^wcag(2\d?)(a{1,3})$/)
  if (level) {
    const v = level[1].length === 1 ? `${level[1]}.0` : `${level[1][0]}.${level[1].slice(1)}`
    return `WCAG ${v} ${level[2].toUpperCase()}`
  }
  const sc = tag.match(/^wcag(\d)(\d)(\d+)$/)
  return sc ? `SC ${sc[1]}.${sc[2]}.${sc[3]}` : tag
}

export function timeAgo(iso) {
  if (!iso) return ''
  const s = Math.round((Date.now() - new Date(iso).getTime()) / 1000)
  if (s < 45) return 'just now'
  const units = [[60, 'minute'], [3600, 'hour'], [86400, 'day']]
  for (let i = units.length - 1; i >= 0; i--) {
    const [size, name] = units[i]
    if (s >= size) {
      const n = Math.round(s / size)
      return `${n} ${name}${n === 1 ? '' : 's'} ago`
    }
  }
  return 'just now'
}

export function seconds(s) {
  if (s == null) return null
  if (s < 60) return `${s.toFixed(1)} s`
  return `${Math.floor(s / 60)} min ${Math.round(s % 60)} s`
}

export function pathOf(url) {
  try { return new URL(url).pathname } catch { return url }
}

export function hostOf(url) {
  try { return new URL(url).host } catch { return url }
}

export function useHashRoute() {
  const read = () => window.location.hash.replace(/^#\/?/, '')
  const [route, setRoute] = useState(read())
  useEffect(() => {
    const onChange = () => setRoute(read())
    window.addEventListener('hashchange', onChange)
    return () => window.removeEventListener('hashchange', onChange)
  }, [])
  return route
}

export function usePoll(fn, deps, intervalMs, active = true) {
  const [data, setData] = useState(null)
  const [error, setError] = useState(null)
  const load = useCallback(async () => {
    try {
      setData(await fn())
      setError(null)
    } catch (e) {
      setError(e)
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

// Small inline icons (decorative only). Several are from Heroicons (MIT, see THIRD_PARTY_NOTICES.md).
const PATHS = {
  search: 'M21 21l-4.3-4.3M10.5 18a7.5 7.5 0 100-15 7.5 7.5 0 000 15z',
  wrench: 'M11.4 6.6a4.5 4.5 0 015.9 5.9l4.2 4.2a2 2 0 01-2.8 2.8l-4.2-4.2a4.5 4.5 0 01-5.9-5.9l2.7 2.7 2.1-.6.6-2.1-2.6-2.8z',
  check: 'M4.5 12.75l6 6 9-13.5',
  shield: 'M12 3l7.5 3v6c0 4.5-3.2 7.9-7.5 9-4.3-1.1-7.5-4.5-7.5-9V6L12 3zm-3 9l2 2 4-4',
  arrowLeft: 'M10.5 19.5L3 12m0 0l7.5-7.5M3 12h18',
  arrowRight: 'M13.5 4.5L21 12m0 0l-7.5 7.5M21 12H3',
  chevron: 'M8.25 4.5l7.5 7.5-7.5 7.5',
  download: 'M3 16.5v2.25A2.25 2.25 0 005.25 21h13.5A2.25 2.25 0 0021 18.75V16.5M7.5 12l4.5 4.5m0 0l4.5-4.5M12 16.5V3',
  external: 'M13.5 6H5.25A2.25 2.25 0 003 8.25v10.5A2.25 2.25 0 005.25 21h10.5A2.25 2.25 0 0018 18.75V10.5m-10.5 6L21 3m0 0h-5.25M21 3v5.25',
  cursor: 'M15 15l6 6M9.5 4.5l1.5 12 3-4.5 4.5-1.5-9-6z',
  user: 'M15.75 6a3.75 3.75 0 11-7.5 0 3.75 3.75 0 017.5 0zM4.5 20.1a7.5 7.5 0 0115 0',
  cpu: 'M9 3v1.5M15 3v1.5M9 19.5V21M15 19.5V21M3 9h1.5M3 15h1.5M19.5 9H21M19.5 15H21M6.75 19.5h10.5a2.25 2.25 0 002.25-2.25V6.75A2.25 2.25 0 0017.25 4.5H6.75A2.25 2.25 0 004.5 6.75v10.5a2.25 2.25 0 002.25 2.25zM9 9h6v6H9z',
  code: 'M17.25 6.75L22.5 12l-5.25 5.25m-10.5 0L1.5 12l5.25-5.25m7.5-3l-4.5 16.5',
  doc: 'M19.5 14.25v-2.6a3.4 3.4 0 00-3.4-3.4h-1.5a1.1 1.1 0 01-1.1-1.1V5.6a3.4 3.4 0 00-3.4-3.4H8.25m2.25 0H5.6c-.6 0-1.1.5-1.1 1.1v17.4c0 .6.5 1.1 1.1 1.1h12.8c.6 0 1.1-.5 1.1-1.1V11.3a9 9 0 00-9-9z',
}

export function Icon({ name, className = 'h-4 w-4' }) {
  return (
    <svg aria-hidden="true" focusable="false" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75"
      strokeLinecap="round" strokeLinejoin="round" className={className}>
      <path d={PATHS[name]} />
    </svg>
  )
}

export function Logo({ className = 'h-7 w-7' }) {
  return (
    <svg aria-hidden="true" focusable="false" viewBox="0 0 32 32" className={className}>
      <rect width="32" height="32" rx="8" fill="#4f46e5" />
      <circle cx="16" cy="8.5" r="2.5" fill="#fff" />
      <path d="M8.5 12.5h15M16 12.5v6m0 0l-4.5 6.5M16 18.5l4.5 6.5" stroke="#fff" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round" fill="none" />
    </svg>
  )
}
