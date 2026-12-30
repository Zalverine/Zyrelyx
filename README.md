# A11yPilot

An autonomous accessibility engineering platform. Give it a website and its source
repository. Distributed browser workers find accessibility violations, AI agents group
them into root causes and write code fixes, and a verifier re-scans the patched build
before anything is proposed as a pull request.

> Built for the Zyrelyx Global AI Hackathon (Dec 1 to 31, 2026).

**[Live demo](https://zalver.tailf6df42.ts.net)** · **[Architecture](ARCHITECTURE.md)** ·
**[Benchmark](bench/RESULTS.md)** · **[Recorded model runs](bench/model-runs)**

![A fix run in the dashboard: 553 violations before, 303 after, using computed fixes only](docs/ui/fix-result.png)

## Try it in two minutes

1. Open the [live demo](https://zalver.tailf6df42.ts.net) and press **Start scan**. The bundled
   broken shop, BrightCart, is already filled in.
2. When the scan is done, press **Find root causes and fix** and watch the four agents.
3. Open a root cause to see its source lines, its diff and the before and after count from the
   re-scan, then download the patch.

On the demo, only the browser that started a scan or fix run can cancel it or approve its patches.
Start your own scan to try that.

If the demo is offline, a [recorded run](https://zalverine.github.io/Zyrelyx/) shows a real result from
December 23, 2026. It is read-only; how to publish or rebuild it is in [deploy/RECORDED.md](deploy/RECORDED.md).

The demo fixes only the bundled shop. If it has no model key set, it applies the computed fixes
and lists the rest for a person. To run everything yourself, see [Run it](#run-it).

## Status

| Stage | State |
|---|---|
| Discover: distributed crawl, axe-core scan, interaction-dependent issues | Working |
| Live dashboard with measured crawl metrics | Working |
| Worker failure recovery (late acks, job reclaim) | Working |
| Source mapping: findings traced to a file and line (95% on the sample shop) | Working |
| Understand: root-cause clustering (design tokens, components, page shells) | Working |
| Plan and execute: computed fixes plus model patches, in three tiers | Working |
| Verify: rebuild, re-scan, reject patches that fix nothing or regress | Working |
| Patch download (`git apply`) | Working |
| Pull request on the source repo, one commit per accepted root cause | Built; tested end to end against a local stand-in for GitHub, not on github.com; off on the demo |
| Measured scaling benchmark (1, 4, 8 workers) and worker-failure test | Working, see [bench/RESULTS.md](bench/RESULTS.md) |
| Public deployment: HTTPS, demo limits, one command ([deploy/README.md](deploy/README.md)) | [Live](https://zalver.tailf6df42.ts.net) |

## Architecture

The full write-up, with failure handling, security and known limits, is in
[ARCHITECTURE.md](ARCHITECTURE.md).

```
React dashboard ──/api──> FastAPI ──> Postgres (scans, pages, findings)
                             │
                             └──> Redis queue ──> Celery browser workers (N)
                                                    Playwright + axe-core
                                                    one job = one page
                                                    new links -> new jobs
```

- **One job per page.** A worker loads the page in a fresh, isolated browser context,
  runs axe-core (WCAG 2.0/2.1/2.2 A and AA plus best practices), opens menus, dialogs and
  disclosures, and scans again to catch issues that only exist after interaction.
  Links it finds on the same origin become new jobs, capped by `max_pages`.
- **Failure recovery.** Jobs are acknowledged only after they finish
  (`acks_late`), so if a worker dies mid-page, Redis hands the job to another worker after
  the visibility timeout (40 s). Retries clear the previous attempt's findings so nothing is
  double counted. Failing pages are tried up to 3 times with backoff.
- **Fair sharing.** Scans share the workers through queue priorities: every scan's first pages go
  before anyone's later ones, and a site with very slow pages steps back until others are served.
- **Measured metrics only.** Throughput, page latency, queue wait, retries and per-worker
  counts are computed from recorded timestamps in Postgres.
- **Untrusted input.** The browser has no direct network access. Every connection, including
  redirects and WebSockets, goes through a proxy in the worker that refuses private and reserved
  addresses, except hosts in `ALLOWED_PRIVATE_HOSTS` (the bundled sample site). Workers run as a
  non-root user with memory and CPU limits.
- **Honest results.** Findings are split into automatically detected violations,
  issues only found after interaction, and items axe could not decide (needs human
  review). Automated checks cover part of WCAG, so the app never claims full conformance.

## The agent loop

After a scan, **Find root causes and fix** starts a remediation run on the `remediate` queue.
Four agents run as stages of one persisted state machine; the dashboard follows each stage.

| Agent | What it does | Model calls |
|---|---|---|
| Analysis | Builds the project with a Vite plugin that tags every DOM element in JSX with `data-a11y-src="file:line:col"`, serves that build locally and re-scans every page. Each finding now carries its exact source line and the chain of ancestor lines. Items axe cannot decide go to a human-review list. | none |
| Root cause | Groups findings by what has to change: contrast failures by the CSS custom property that produces the colour, landmark failures by the outermost wrapper, everything else by source file. 670 violations on the sample site become 22 root causes. | none |
| Remediation | Computes what maths can solve: a new token colour that keeps the hue and meets the required ratio against every background it is used on, the page language. For the rest, one model call per source file covers every root cause in it (so edits to one file never conflict), with screenshots of failing images for vision. Edits are exact find/replace pairs that must match once. | one per file |
| Verification | Applies every proposed patch, rebuilds, re-scans every page and compares element by element (source location, plus colours for contrast). It rejects patches that fix nothing, add failures, break the build, or make a page crash or lose content, finding the patch at fault by source or by binary search. It repeats until a round is clean, so the final count covers exactly the accepted patches. | none |

**Tiers.** *Safe* patches (computed and verified) apply automatically. *Approve* patches
(verified, but they write words people will hear or change structure: labels, alt text,
landmarks) wait for a click. *Human* items have no verified patch; the card explains why
and what to do, and asks a question when the model could not tell an image's purpose.

**Models.** Free tiers only. Gemini first (`gemini-3.8-flash`, `3.6-flash`, `3.5-flash`,
`3.5-flash-lite`, `3.1-flash-lite`; each has its own quota) with JSON output and image
input, then Groq, then OpenRouter, using whichever keys are set. Free keys get no Pro
models (they answer 429 with a zero quota), so those are skipped for an hour after one
try. A model that is overloaded (503, a per-minute 429, no answer within 45 s) moves to
the back of the list for two minutes, so the next file starts with a model that answered.
Every response is cached by a hash of the prompt, calls are paced per provider, every
call is logged to `llm_calls`, and a run stops asking after 15 minutes of model time or
three failed files in a row. Without any key the loop still runs: computed fixes are
applied and verified, and the rest are listed for a person.

**Overlapping answers.** One model answer can change the same element under two root
causes (an icon link's name and its image's alt text). The second copy is not a failure:
it is rebased onto the first patch when its target can still be found, or the root cause
is folded into the patch that already fixes it and its failures are verified there. The
model can also say so itself (`fixed_by`). Patches that add a CSS class no stylesheet in
the project defines are flagged for the reviewer.

**Untrusted code.** Installing and building the project under repair runs its code. That
happens only in the `builder` container, which has no network, no keys and no access to the
database, the job queue or other runs' files. The remediation worker sends it the source and
gets the built site back over a Unix socket. Package downloads pass through the same guard
as the scanner, so they can reach the public internet and nothing private. Every step ends
by killing whatever the project left running, and install scripts are off
(`npm ci --ignore-scripts`). Outside Docker Compose, without `BUILDER_SOCKET`, builds run in
the worker itself with the keys removed from their environment. The sandbox shares the host's
kernel, so the public demo still repairs only its own shop.

## From patch to pull request

The downloaded patch uses paths inside the project that was fixed. For the bundled shop, apply it from
the root of this repository with `git apply --directory=sample-site <file>.patch`.

Give the run a GitHub repository, optionally a folder inside it:
`https://github.com/you/site` or `https://github.com/you/monorepo/tree/main/apps/web`.
The run records the exact commit it analysed. **Open pull request** then creates a branch
`a11ypilot/fix-<run>` on top of that commit with **one commit per accepted root cause**
(safe patches plus the ones you approved), each message stating the cause, the fix and
the verified before/after count, and opens a pull request listing what was fixed and
what still needs a person. It uses the Git Data API, so nothing is cloned or pushed from
the server. A patch that builds on one you did not approve is left out and named. This has been
tested against a local stand-in for GitHub, not on github.com. Needs `GITHUB_TOKEN` (Contents and Pull requests: read and write).

Large sites: pages built from the same template share their source, so verification
re-scans at most 3 pages per template (`/products/:id`) and 60 pages overall.

## Run it

Requires Docker with Compose 2.24 or newer, and about 10 GB of free disk. The first build downloads
the browser images, so it can take several minutes. Ports 8080, 8000 and 4173 must be free.

```bash
git clone https://github.com/Zalverine/Zyrelyx.git
cd Zyrelyx
docker compose up -d --build --scale worker=4
```

- Dashboard: http://localhost:8080
- API docs: http://localhost:8000/docs
- Broken sample site: http://localhost:4173 (scan it as `http://sample-site:4173/`)

Open the dashboard, press **Start scan**, then **Find root causes and fix**. Leave **Source
repository** empty to fix the bundled shop. No key is needed: without one, the computed fixes are
applied and verified, and the rest are listed for a person.

To let the agents write patches with a model, copy `.env.example` to `.env`, add a free Gemini key
from https://aistudio.google.com/apikey, and run the `docker compose up` command above again.
`docker compose restart` does not read `.env` again.

The scanner refuses `localhost` and private addresses, so it cannot scan a site that runs only on
your own machine. Use a public address or the bundled shop.

Change the number of browser workers at any time:

```bash
docker compose up -d --scale worker=8
```

Without `--scale`, `docker compose up` goes back to one worker. `docker compose down` stops
everything and keeps your scans; add `-v` to delete them too.

Building behind a TLS-inspecting proxy? Pass its CA certificate as a build secret:
`docker build --secret id=extra_ca,src=/path/to/ca.crt ...`.

To put it on the internet (HTTPS through Caddy, public-demo limits, everything restarts
on its own), see [deploy/README.md](deploy/README.md), or [deploy/LAPTOP.md](deploy/LAPTOP.md)
for a spare laptop behind Tailscale Funnel:

```bash
SITE_ADDRESS=demo.example.com docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build --scale worker=3
```

## The sample site

`sample-site/` is BrightCart, a small React shop with deliberate accessibility problems
for demos and tests: low-contrast design tokens (`--color-muted`, `--color-brand`),
images without alt text, icon-only buttons and links, placeholder-only form fields, a
missing `lang` attribute, no `main` landmark, skipped heading levels, and an FAQ whose
hidden answer contains an unlabelled image that only appears after interaction.
Every issue is marked with a `KNOWN ISSUE` comment. Do not copy its patterns.

## Benchmark

```bash
CATALOG_SIZE=200 docker compose up -d --build     # sample shop with 200 product pages
python3 scripts/bench.py --workers 1,4,8 --runs 3 --kill
```

The script scales the browser workers, runs a discarded warm-up, crawls the site 3 times
per setting, samples `docker stats`, and with `--kill` kills a worker mid-crawl to
measure recovery. Timings come from page timestamps in Postgres.

Measured on Dec 3, 2026 on a laptop with 10 cores and 16 threads (Docker Desktop on
WSL2), crawling the sample shop with 200 product pages: 212 pages and 9,594 violations
per crawl. Each worker has 1 CPU, 1 GiB, one Chromium and one page at a time.

| Workers | Pages/s (mean ± sd of 3 runs) | Speed-up | Efficiency | Avg time per page |
|---|---|---|---|---|
| 1 | 0.65 ± 0.04 | 1.00x | 100% | 1.52 s |
| 4 | 2.21 ± 0.02 | 3.42x | 85% | 1.74 s |
| 8 | 2.97 ± 0.09 | 4.59x | 57% | 2.45 s |

All 9 crawls finished every page with no retries and no failures. From 4 to 8 workers the
time per page rises by 40% while the workers use about 4.9 of the 8 CPUs they are
allowed, so the limit is not the workers' own CPU. Likely candidates are the single
sample-site server, Postgres and the laptop's physical cores; we have not isolated it yet.

**Worker failure.** With 4 workers, a worker container was killed with `docker kill` in the
middle of a page. Another worker picked that page up 37.5 s later (late acknowledgement,
40 s Redis visibility timeout). The crawl finished all 212 pages with none failed, and found the
same 9,594 violations as the undisturbed runs.

That time varied, because workers then looked for lost jobs only every 100 s. They now look about
every 10 s: in two later tests, a small scan finished 50 and 51 s after a worker was killed.

The crawler has since gained extra safety checks, which made a page about 10% slower in a
side-by-side test (1.46 s against 1.32 s). The benchmark has not been repeated.

Full table, CPU and memory: [bench/RESULTS.md](bench/RESULTS.md) and `bench/results.json`.

## Real model runs

Four fix runs on the sample shop with a free Gemini key, on 15 representative pages (at most
3 per page template). Full output of runs 1, 2 and 4, including every patch:
[bench/model-runs](bench/model-runs). Run 4 is the one in the demo video.

| Run | Code | Violations before → after (re-scan) | Patches verified / rejected | Model calls | Time |
|---|---|---|---|---|---|
| 1 | `d861be6` | 553 → 2 | 18 / 0 | 10 | 521 s |
| 2 | `c634e12` | 553 → 0 | 21 / 0 | 12 | 422 s |
| 3 | `2902ac2` | 553 → 61 | 18 / 2 | 12 | 224 s |
| 4 | `640a747` | 553 → 166 | 16 / 4 | 12 | 298 s |

The after counts are with every verified patch applied, including those that wait for a person.
The three computed fixes that apply on their own take 553 to 303, with no model call.

The verifier became stricter before run 4: it now also rejects patches that crash or empty a page. The recorded patches of runs 1 and 2 were checked again with it on 12 pages, which took 469
violations to 2 and 469 to 0, with no page damaged.

Results vary because the model does. In run 4 the build failed twice, on an unclosed `<nav>` in the
shared header and an unclosed `<label>`. The verifier of that commit rejected every patch to a file
that did not build, so a second header patch, which only added labels, went too. A fourth patch
added landmark failures. That is why more violations remain. The verifier now looks for the one
patch at fault in a file; run 4 has not been repeated with that change. In run 3 the verifier rejected one patch that broke the
build and one that added landmark failures, and kept the rest.

Run 1 showed what run 2 fixes. The first model in the chain answered 503 or timed out
every time (90 s per timeout), so two files got no fix. Two root causes changed the same
image, so one patch could not be applied. A footer patch named two example.com links
"Facebook" and "Twitter", and a label used an `sr-only` class the site does not define.
In run 2, busy models were moved aside after one failure (9 attempts failed with 503 or a
timeout and fell through to the next model), the image root cause was folded into the
link-name patch that already fixed it, the footer patch became a question for a person
("What are the specific social media platforms for these links?"), and the label is visible.

Every count above comes from rebuilding the patched code and scanning it again. Automated
checks still cannot prove alt text is right: the size-chart alt text was read from the
image and matches it, but run 2 calls the same team illustration decorative on one page
and describes it on another. That is why patches that change words wait for a person.

## Tests

```bash
cd backend
pip install -r requirements.txt pytest
pytest                    # fast tests; the ones that need Postgres are skipped without it
playwright install chromium
pytest -m integration     # needs Postgres, Node and Chromium
```

The integration tests run the agent loop on the sample site and the scanner against hostile and
broken pages. A scripted model stands in for the real one and includes a deliberately harmful
patch, which must be rejected while the good ones verify. They test the loop, not model quality. One
integration test holds the dashboard to its own standard: our scanner must find nothing on it, and
keyboard focus must stay visible.

## Repository layout

```
backend/       FastAPI API, Celery tasks, Playwright + axe scanner, agents
frontend/      React + Tailwind dashboard
sample-site/   Deliberately inaccessible demo shop
bench/         Benchmark results and recorded model runs
deploy/        Guides for a server and for a spare laptop
scripts/       The benchmark script
```

## Limits

- Fixes work on Vite projects with React JSX that npm can install. pnpm workspaces and catalogs, and
  frameworks such as Next.js, are refused with a message that says so. Scanning works on public
  sites that need no login.
- Only HTML elements written in the project's own JSX are traced. Elements that a component library
  makes, such as MUI's, are found but not traced, so they get no patch.
- Every fix result above is from the bundled shop, whose defects were planted on purpose. Fixes
  have not been measured on other projects.
- Automated checks cover part of WCAG. Passing them is not full conformance.

More in [ARCHITECTURE.md](ARCHITECTURE.md#8-security-and-guardrails).

## Third-party components

- [axe-core](https://github.com/dequelabs/axe-core) 4.11.0 (MPL-2.0), vendored in
  `backend/app/vendor/`.
- [Babel](https://babeljs.io) (MIT), installed into the image from npm, to tag JSX with its source lines.
- [Heroicons](https://heroicons.com) (MIT), several icon outlines in `frontend/src/ui.jsx`. Its
  licence text is in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
- [Playwright](https://playwright.dev), FastAPI, Pydantic, Celery, Redis, PostgreSQL, SQLAlchemy,
  React, React Router, Vite, Tailwind CSS, PostCSS, Autoprefixer, nginx, Caddy, httpx, psycopg and Uvicorn, used under their
  open-source licences.
- Models, through their public APIs: Google Gemini Flash, with Groq and OpenRouter as optional
  fallbacks.
- Built with [Claude Code](https://claude.com/claude-code) as a coding assistant.
