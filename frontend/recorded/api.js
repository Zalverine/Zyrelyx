import run from '../../bench/model-runs/run4.json'

// Stands in for src/api.js in the recorded copy: the saved answer of a real run, and no server.
const readOnly = () => Promise.reject(new Error('This is a recording, so nothing can be changed.'))

export const api = {
  getRemediation: async () => ({ ...run, can_change: false }),
  decide: readOnly,
  openPullRequest: readOnly,
  patchUrl: (id, include = 'accepted') => `./recorded/run4-${include}.patch`,
}
