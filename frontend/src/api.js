const BASE = import.meta.env.VITE_API_URL || ''

const FIELDS = { url: 'Website URL', repo_url: 'Source repository', max_pages: 'Max pages', label: 'Label' }

// An error in words a visitor can act on. The API's own messages are written for people already.
function explain(status, detail) {
  if (typeof detail === 'string') return detail.charAt(0).toUpperCase() + detail.slice(1)
  if (Array.isArray(detail)) {
    return detail.map((d) => `${FIELDS[d.loc?.at(-1)] || d.loc?.at(-1) || 'Input'}: ${d.msg}`).join('. ')
  }
  if ([502, 503, 504].includes(status)) return 'The server is restarting or busy. Try again in a minute.'
  return `The server answered with an error (${status}).`
}

// A random id for this browser. The public demo lets only the visitor who started a scan or fix
// run change it; without storage (some private modes) the id lasts until the page is closed.
const visitor = (() => {
  const fresh = Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, '0')).join('')
  try {
    const known = localStorage.getItem('a11ypilot-visitor')
    if (!known) localStorage.setItem('a11ypilot-visitor', fresh)
    return known || fresh
  } catch {
    return fresh
  }
})()

async function request(path, options = {}) {
  let res
  try {
    res = await fetch(`${BASE}${path}`, { headers: { 'content-type': 'application/json', 'x-visitor': visitor }, ...options })
  } catch {
    throw new Error('The server cannot be reached. Check your connection and try again.')
  }
  if (!res.ok) {
    let detail = null
    try { detail = (await res.json()).detail } catch { /* not JSON */ }
    throw Object.assign(new Error(explain(res.status, detail)), { status: res.status })
  }
  return res.json()
}

export const api = {
  health: () => request('/api/health'),
  listScans: () => request('/api/scans'),
  getScan: (id) => request(`/api/scans/${id}`),
  getFindings: (id) => request(`/api/scans/${id}/findings`),
  createScan: (body) => request('/api/scans', { method: 'POST', body: JSON.stringify(body) }),
  cancelScan: (id) => request(`/api/scans/${id}/cancel`, { method: 'POST' }),
  workers: () => request('/api/workers'),
  listRemediations: (scanId) => request(`/api/scans/${scanId}/remediations`),
  startRemediation: (scanId, body) => request(`/api/scans/${scanId}/remediations`, { method: 'POST', body: JSON.stringify(body) }),
  getRemediation: (id) => request(`/api/remediations/${id}`),
  decide: (rcId, decision) => request(`/api/root-causes/${rcId}/decision`, { method: 'POST', body: JSON.stringify({ decision }) }),
  openPullRequest: (id) => request(`/api/remediations/${id}/pull-request`, { method: 'POST' }),
  patchUrl: (id, include = 'accepted') => `${BASE}/api/remediations/${id}/patch?include=${include}`,
}
