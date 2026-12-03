import { useEffect, useState } from 'react'
import { api } from './api.js'

// True on the public demo, where fixes run on the bundled sample site only.
export function useDemo() {
  const [demo, setDemo] = useState(false)
  useEffect(() => { api.health().then((h) => setDemo(!!h.public_demo)) }, [])
  return demo
}
