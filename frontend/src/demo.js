import { createContext, useContext } from 'react'

// Server facts from /api/health, read in App: whether this is the public demo (fixes run on the
// bundled sample site only), the page limit, and whether the AI model can be used.
export const HealthContext = createContext(null)

export const useHealth = () => useContext(HealthContext)
export const useDemo = () => !!useHealth()?.public_demo
