# A11yPilot

An autonomous accessibility engineering platform. Give it a website and its source
repository. Distributed browser workers find accessibility violations, AI agents group
them into root causes and write code fixes, and a verifier re-scans the patched build
before anything is proposed as a pull request.

> Built for the Zyrelyx Global AI Hackathon (Dec 1 to 7, 2026).

## Status

| Stage | State |
|---|---|
| Discover: distributed crawl, axe-core scan, interaction-dependent issues | Working |
| Live dashboard with measured crawl metrics | Working |
| Worker failure recovery (late acks, job reclaim) | Working |
| Understand: root-cause clustering | Next |
| Plan, execute, verify: agents, patches, re-scan, pull request | Next |

## Architecture (current)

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
  double counted. Failing pages are retried up to 3 times with backoff.
- **Measured metrics only.** Throughput, page latency, queue wait, retries and per-worker
  counts are computed from recorded timestamps in Postgres.
- **Untrusted input.** Scan URLs and every request the page makes are checked: hosts
  that resolve to private, loopback, link-local or reserved addresses are blocked unless
  listed in `ALLOWED_PRIVATE_HOSTS` (the bundled sample site). Workers run as a non-root
  user with memory and CPU limits.
- **Honest results.** Findings are split into automatically detected violations,
  issues only found after interaction, and items axe could not decide (needs human
  review). Automated checks cover part of WCAG, so the app never claims full conformance.

## Run it

Requires Docker.

```bash
docker compose up -d --build --scale worker=4
```

- Dashboard: http://localhost:8080
- API docs: http://localhost:8000/docs
- Broken sample site: http://localhost:4173 (scan it as `http://sample-site:4173/`)

Change the number of browser workers at any time:

```bash
docker compose up -d --scale worker=8
```

Building behind a TLS-inspecting proxy? Pass its CA certificate as a build secret:
`docker build --secret id=extra_ca,src=/path/to/ca.crt ...`.

## The sample site

`sample-site/` is BrightCart, a small React shop with deliberate accessibility problems
for demos and tests: low-contrast design tokens (`--color-muted`, `--color-brand`),
images without alt text, icon-only buttons and links, placeholder-only form fields, a
missing `lang` attribute, no `main` landmark, skipped heading levels, and an FAQ whose
hidden answer contains an unlabelled image that only appears after interaction.
Every issue is marked with a `KNOWN ISSUE` comment. Do not copy its patterns.

## Repository layout

```
backend/       FastAPI API, Celery tasks, Playwright + axe scanner
frontend/      React + Tailwind dashboard
sample-site/   Deliberately inaccessible demo shop
```

## Third-party components

- [axe-core](https://github.com/dequelabs/axe-core) 4.11.0 (MPL-2.0), vendored in
  `backend/app/vendor/`.
- [Playwright](https://playwright.dev), FastAPI, Celery, Redis, PostgreSQL, SQLAlchemy,
  React, Vite and Tailwind CSS, used under their open-source licences.
