// A11yPilot instrumented build.
//
// Copied into the root of the project being analysed and run with `node`, so `vite`
// resolves from that project's own node_modules. `@babel/core` does too when the project has it;
// new Vite projects do not, so A11yPilot brings its own (A11YPILOT_TOOLS). It builds the project
// with its own Vite config plus one extra plugin that tags every lowercase (DOM) JSX
// element with data-a11y-src="<file>:<line>:<col>". Scanning that build tells us
// exactly which line of source produced each failing element.
//
// Usage: node instrumented-build.mjs <outDir> [--no-instrument]

import { createRequire } from 'node:module'
import path from 'node:path'
import { build, loadConfigFromFile, mergeConfig } from 'vite'

const root = process.cwd()
const outDir = path.resolve(process.argv[2] || 'a11ypilot-dist')
const instrument = !process.argv.includes('--no-instrument')

async function loadBabel() {
  try {
    const mod = await import('@babel/core')
    return mod.default || mod
  } catch {
    try {
      return createRequire(path.join(process.env.A11YPILOT_TOOLS, 'package.json'))('@babel/core')
    } catch {
      return null
    }
  }
}

function sourceTagPlugin(babel) {
  const t = babel.types
  return {
    name: 'a11ypilot-source-tags',
    enforce: 'pre',
    async transform(code, id) {
      const file = id.split('?')[0]
      if (!/\.(jsx|tsx)$/.test(file) || file.includes('node_modules')) return null
      const rel = path.relative(root, file).split(path.sep).join('/')
      const parserPlugins = file.endsWith('.tsx') ? ['jsx', 'typescript'] : ['jsx']
      const result = await babel.transformAsync(code, {
        filename: file,
        babelrc: false,
        configFile: false,
        sourceMaps: true,
        parserOpts: { plugins: parserPlugins },
        plugins: [
          () => ({
            visitor: {
              JSXOpeningElement(p) {
                const name = p.node.name
                if (name.type !== 'JSXIdentifier' || !/^[a-z]/.test(name.name)) return
                const has = p.node.attributes.some(
                  (a) => a.type === 'JSXAttribute' && a.name && a.name.name === 'data-a11y-src',
                )
                if (has || !p.node.loc) return
                const { line, column } = p.node.loc.start
                p.node.attributes.push(
                  t.jsxAttribute(t.jsxIdentifier('data-a11y-src'), t.stringLiteral(`${rel}:${line}:${column + 1}`)),
                )
              },
            },
          }),
        ],
      })
      return result ? { code: result.code, map: result.map } : null
    },
  }
}

const loaded = await loadConfigFromFile({ command: 'build', mode: 'production' }, undefined, root)
const userConfig = loaded ? loaded.config : {}
const plugins = []
let instrumented = false
if (instrument) {
  const babel = await loadBabel()
  if (babel) {
    plugins.push(sourceTagPlugin(babel))
    instrumented = true
  }
}

await build(
  mergeConfig(userConfig, {
    root,
    configFile: false,
    base: '/',
    logLevel: 'warn',
    plugins,
    build: { outDir, emptyOutDir: true },
  }),
)

console.log(JSON.stringify({ ok: true, outDir, instrumented }))
