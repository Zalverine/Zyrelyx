import { fileURLToPath } from 'node:url'
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import autoprefixer from 'autoprefixer'
import tailwindcss from 'tailwindcss'

const here = (path) => fileURLToPath(new URL(path, import.meta.url))

// Builds the read-only copy of run 4 into docs/, which GitHub Pages can serve.
// It uses the dashboard's own components; only the API client is swapped for recorded data.
export default defineConfig({
  root: here('.'),
  base: './', // the site lives under /<repository>/
  plugins: [
    {
      name: 'recorded-api',
      enforce: 'pre',
      resolveId: (id) => (id === './api.js' ? here('api.js') : null),
    },
    react(),
  ],
  css: {
    postcss: {
      plugins: [
        tailwindcss({ content: [here('*.{html,jsx}'), here('../src/**/*.{js,jsx}')] }),
        autoprefixer(),
      ],
    },
  },
  build: {
    outDir: here('../../docs'),
    emptyOutDir: false, // docs/ui holds the README's pictures
    rollupOptions: {
      output: { entryFileNames: 'recorded/app.js', assetFileNames: 'recorded/[name][extname]' },
    },
  },
})
