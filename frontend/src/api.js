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

export const api = {
  listScans: () => request('/api/scans'),
  getScan: (id) => request(`/api/scans/${id}`),
  getFindings: (id) => request(`/api/scans/${id}/findings`),
  createScan: (body) => request('/api/scans', { method: 'POST', body: JSON.stringify(body) }),
  cancelScan: (id) => request(`/api/scans/${id}/cancel`, { method: 'POST' }),
  workers: () => request('/api/workers'),
}
