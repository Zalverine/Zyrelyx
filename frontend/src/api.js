const BASE = import.meta.env.VITE_API_URL || ''

async function request(path, options = {}) {
  const res = await fetch(`${BASE}${path}`, {
    headers: { 'content-type': 'application/json' },
    ...options,
  })
  if (!res.ok) {
    let detail = res.statusText
    try { detail = (await res.json()).detail || detail } catch { /* not JSON */ }
    throw new Error(typeof detail === 'string' ? detail : JSON.stringify(detail))
  }
  return res.json()
}

let healthOnce = null

export const api = {
  // Read once: whether this is the public demo (fixes limited to the sample site).
  health: () => (healthOnce ||= request('/api/health').catch(() => ({ ok: false }))),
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
