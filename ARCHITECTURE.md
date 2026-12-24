# A11yPilot architecture

A11yPilot takes a running website and its source repository. It finds accessibility
failures in a real browser, traces them back to the code that causes them, writes fixes,
proves the fixes with a second scan, and hands back a patch or a pull request.

This document describes the system as built and as planned. Each section marks what
exists in the repository today (**built**) and what is designed but not yet written
(**planned**). Performance numbers appear only in the results table of
[section 9](#9-scalability-plan). That table is filled in only from recorded runs. This
document does not estimate any numbers.

---

## 1. Goals and non-goals

**Goals**

1. **Find** WCAG 2.x A/AA failures across a whole site, including failures that only
   appear after a menu, dialog or disclosure is opened.
2. **Understand** the failures by grouping thousands of element-level findings into a
   small number of root causes in the source code. For example, one design token causes
   140 contrast failures on 18 pages.
3. **Fix** each root cause with a small, reviewable code edit.
4. **Verify** every fix by building the patched site and scanning it again. A fix is
   reported only if its findings are gone and no new findings appeared.
5. **Scale** horizontally. Adding browser workers must make crawls faster. Losing a
   worker must not lose or double-count work.
6. Run entirely on **free model tiers**.

**Non-goals**

- Claiming WCAG conformance. Automated checks cover only part of WCAG. Items that axe
  cannot decide are reported as *needs human review* and are never auto-fixed.
- Rewriting application logic. Edits are limited to markup, attributes, styles and copy.
- Merging anything. A11yPilot proposes a PR, and a human merges it.

---

## 2. Tech stack

| Layer | Choice | Why |
|---|---|---|
| API | FastAPI (Python 3.12) | Typed request models, OpenAPI docs for free, same language as the workers |
| Job queue | Celery 5 on Redis 7 | Late acknowledgement and a visibility timeout make worker crash recovery a broker feature, not custom code |
| State | PostgreSQL 16 (SQLAlchemy 2) | Source of truth for scans, pages, findings, fix runs and metrics. Row locks and unique constraints make concurrent workers safe |
| Browser scanning | Playwright (Chromium) + axe-core 4.11 (vendored) | Real rendering, so client-side React pages are scanned as users see them |
| LLM | `gemini-3.5-flash` → `gemini-3.1-flash-lite` → `gemini-2.5-flash` → Groq → OpenRouter free models | All free tiers. One thin adapter, JSON output validated against Pydantic schemas |
| Agents | One staged Celery task per fix run (`remediate` queue), with stage state in Postgres | No agent framework. Each stage is inspectable, resumable and testable on its own |
| Source mapping | Vite plugin that tags JSX elements with `data-a11y-src="file:line:col"` | Every finding points at its exact source line, so nothing is guessed from text search |
| Source edits | git + validated search-and-replace edits | Every change is a reviewable diff. Nothing is regenerated wholesale |
| Verification build | Node 22 inside the remediate worker image | Builds the patched site exactly as the project's own build does |
| PR delivery | GitHub REST API with a fine-grained token | Scoped to one repository, with contents and pull-request write access only |
| Dashboard | React 18, Vite, Tailwind | Live scan progress, findings, root causes, diffs and metrics |
| Packaging | Docker Compose (one image for API and browser workers) | `--scale worker=N` is the whole scaling interface on one host |

Not used, on purpose: LangChain, LangGraph and similar frameworks. They add dependencies
and hide control flow, and this pipeline needs neither dynamic tool choice nor long
conversations. Each agent is a single structured call with deterministic code around it.

---

## 3. System overview

```mermaid
flowchart LR
    U[User / dashboard] -->|REST /api| API[FastAPI]
    API --> PG[(Postgres<br/>scans, pages, findings,<br/>root causes, fix runs)]
    API -->|enqueue| R[(Redis broker)]

    subgraph BP["queue: pages · N browser workers"]
        W1[Worker 1<br/>Playwright + axe]
        W2[Worker 2]
        WN[Worker N]
    end
    R --> W1 & W2 & WN
    W1 & W2 & WN -->|findings, new links| PG
    W1 & W2 & WN -->|new page jobs| R

    subgraph RQ["queue: remediate · one fix-run task, staged"]
        S[Source-map build<br/>Vite plugin tags JSX<br/>+ re-scan]
        G[Grouper]
        D[Deterministic fixers<br/>contrast, lang]
        M[File remediator<br/>1 LLM call per file]
        V[Verifier<br/>build + serve + re-scan]
    end
    R --> S --> G
    G --> D --> V
    G --> M --> V
    M <-->|JSON, cached| LLM[LLM gateway<br/>Gemini → Groq → OpenRouter]
    V -->|before/after diff| PG
    V -->|patch / PR| GH[GitHub]

    T[Target site] -.->|HTTP, SSRF-guarded| W1
    REPO[Source repo] -.->|git clone| S
```

Every worker is stateless. All state lives in Postgres, and all pending work lives in
Redis. A worker can be killed at any moment, and the work it held is redelivered to
another worker.

---

## 4. Components

### 4.1 API (built)
`backend/app/main.py`. It validates scan requests with the SSRF guard in
`backend/app/safety.py`, creates the `Scan` and root `Page` rows, and enqueues the first
job. It serves scan state, findings grouped by rule, worker liveness (a Celery broadcast
ping) and metrics. Every metric is computed from timestamps recorded in Postgres.

**Planned endpoints**

- `POST /api/scans/{id}/fix`: start a fix run (needs `repo_url`)
- `GET /api/fix-runs/{id}`: state, root causes, edits, verification
- `GET /api/fix-runs/{id}/patch`: unified diff download
- `POST /api/fix-runs/{id}/pr`: open the PR
- `GET /api/scans/{id}/metrics.json`: raw per-page timings for the benchmark script

### 4.2 Browser workers (built)
`backend/app/tasks.py` and `backend/app/scanner.py`. One Celery task scans one page:

1. Mark the page `running` and increment `attempts`. Delete findings from any earlier
   attempt, so a retry never double-counts.
2. Open a fresh, isolated browser context. Every request goes through the SSRF guard.
3. Load the page, wait for `load` and then up to 5 s for `networkidle`.
4. Run axe-core with the tags `wcag2a`, `wcag2aa`, `wcag21a`, `wcag21aa`, `wcag22aa` and
   `best-practice`. Keep both violations and `incomplete` results (shown as *needs review*).
5. Open up to `MAX_INTERACTIONS` menus, dialogs and disclosures, and re-run axe after each
   one. DOM marking tells genuinely new failures apart from known failures whose
   selectors merely shifted. New failures are stored with `state = interaction`.
6. Store the findings. Lock the scan row, insert new same-origin links up to `max_pages`
   (the unique constraint deduplicates them), and enqueue them.
7. If no pages are queued or running, mark the scan `done`.

Each worker process keeps one Chromium instance and reconnects if it crashes.

### 4.3 Remediate worker (in progress)
This worker runs on the `remediate` queue. Its image is the backend image with Node 22
added. One task carries a whole fix run through its stages: source-mapping build,
grouping, deterministic fixers, file remediator, then verifier. See
[section 6](#6-agent-design). Concurrency is 1 per container, because builds are
CPU-heavy. More containers run more fix runs in parallel.

### 4.4 Reaper (in progress)
Celery beat runs this task every 30 s. It requeues pages stuck in `running` or `queued`
(see [section 7](#7-failure-handling)). Redis runs with AOF persistence, so queued jobs
survive a restart.

### 4.5 LLM gateway (planned)
`backend/app/llm.py` is the only module that talks to a model.

- **Provider chain:** `gemini-3.5-flash` → `gemini-3.1-flash-lite` → `gemini-2.5-flash`
  → Groq → OpenRouter free models. A provider is skipped while its circuit breaker is open: after 3
  consecutive failures, it is skipped for 60 s.
- **Structured output:** every call names a Pydantic schema. The response is parsed and
  validated. If it is invalid, there is one repair retry that includes the validation
  error. If that also fails, the step fails cleanly.
- **Rate limiting:** a Redis token bucket for each provider, set below the free-tier
  limits shown in each provider's console. Workers wait for a token instead of getting
  HTTP 429 responses.
- **Cache:** `llm_calls` stores `sha256(provider-independent prompt + schema)` → response.
  Re-running a fix on the same scan costs no model calls.
- **Accounting:** every call records the provider, model, latency, input and output
  tokens, whether it was a cache hit, and the outcome. These rows feed the agent metrics.

Data note: Google's pricing page states that free-tier prompts may be used to improve its
products. The demo sends only the public sample site's code. The README tells users not to
send private code on the free tier.

### 4.6 Dashboard (built, extended later)
`frontend/`. It already shows scans, live page progress, per-worker counts, findings by
rule, and the measured metrics. Planned views: root-cause cards (instances, pages, file,
WCAG criterion), side-by-side diffs, the verification table (before, after, fixed,
regressed), and LLM usage.

### 4.7 Sample site (built)
`sample-site/` is BrightCart, a React shop with deliberate, labelled accessibility
defects. It is the demo target and the fixture for end-to-end tests.

---

## 5. Data model

Built tables are `scans`, `pages` and `findings`. Planned additions are marked with ➕.

```mermaid
erDiagram
    SCANS ||--o{ PAGES : has
    SCANS ||--o{ FINDINGS : has
    PAGES ||--o{ FINDINGS : has
    SCANS ||--o{ FIX_RUNS : "fixed by"
    FIX_RUNS ||--o{ ROOT_CAUSES : groups
    ROOT_CAUSES ||--o{ FINDINGS : explains
    ROOT_CAUSES ||--o{ EDITS : "fixed by"
    FIX_RUNS ||--o{ VERIFICATIONS : "checked by"
    FIX_RUNS ||--o{ LLM_CALLS : uses

    FINDINGS {
        int id
        string rule_id
        string kind "violation | review"
        string state "initial | interaction"
        string fingerprint "➕ stable identity"
        string source_loc "➕ file:line:col from build tag"
        json source_chain "➕ ancestor locations"
        int root_cause_id "➕"
    }
    FIX_RUNS {
        string id "➕"
        string scan_id
        string repo_url
        string commit_sha
        string status
        string branch
        string pr_url
    }
    ROOT_CAUSES {
        int id "➕"
        string rule_id
        string group_key
        int instances
        int pages
        string file
        int line
        string css_token "contrast groups"
        string explanation
        string status "pending|fixed|unfixable|needs_human|dropped"
    }
    EDITS {
        int id "➕"
        string file
        string origin "computed | llm"
        text find
        text replace
        bool valid
        string reject_reason
    }
    VERIFICATIONS {
        int id "➕"
        int round
        bool build_ok
        int before_count
        int after_count
        int fixed
        int regressed
        json per_root_cause
    }
    LLM_CALLS {
        string prompt_hash "➕"
        string provider
        string model
        int latency_ms
        int tokens_in
        int tokens_out
        bool cache_hit
        string outcome
    }
```

**Finding fingerprint** (➕). Findings are matched by source location first (section 6.2). The fingerprint is the fallback for elements without a source tag:
`sha1(rule_id | page path | normalised selector | element skeleton)`.

- The normalised selector drops `:nth-child()` and `:nth-of-type()` indexes.
- The element skeleton is the tag name, the sorted class list and the sorted attribute
  names, with text and attribute values removed. Exceptions are `src`, `href` and
  `type`, whose values are kept.

This keeps the identity stable when a fix adds an attribute, such as `alt`, or when a
sibling element appears.

---

## 6. Agent design

A fix run is one Celery task on the `remediate` queue. It moves through fixed stages and
records the state of each stage in Postgres. Stages are deterministic wherever they can
be. The model is called only where judgement or language is needed, and only once per
source file. The model never runs shell commands and never writes files directly. It
returns JSON, and code decides what happens next.

```mermaid
sequenceDiagram
    autonumber
    participant D as Dashboard
    participant API
    participant S as Source-map stage
    participant G as Grouper
    participant F as Fixers (code)
    participant M as File remediator (LLM)
    participant V as Verifier
    participant GH as GitHub

    D->>API: POST /scans/{id}/fix
    API->>S: fix run queued (remediate queue)
    S->>S: clone repo @ commit, build with source-tag plugin,<br/>serve, re-scan the scan's pages
    S->>G: findings with data-a11y-src = file:line:col
    G->>G: group by source location / CSS custom property
    G->>F: contrast tokens, page lang
    F-->>V: computed edits (no model call)
    loop each source file with remaining root causes (rate-limited)
        G->>M: file + every root cause located in it
        M-->>G: {edits:[{find, replace}], per-root-cause notes}
        G->>G: validate (exact-once match, line cap)
    end
    G->>V: all valid edits
    V->>V: apply all → build → serve → re-scan
    V->>V: regressions? drop most-suspected patch, rebuild (≤5 rounds)
    V-->>API: verification + patch
    D->>API: open PR
    API->>GH: branch, commit(s), PR with evidence table
```

### 6.1 Fix run stages

```
queued → source_mapping → grouping → fixing → verifying → ready | partial | failed
                                                  ↺ drop a patch and re-verify (≤5 rounds)
```

All stages run inside one task, and each stage writes its output to Postgres before the
next one starts. If the worker dies, the redelivered task resumes from the last
completed stage instead of starting over. Splitting the stages into separate tasks is
left for later. It only matters once several fix runs need to share a pool.

### 6.2 Source mapping (deterministic)
Mapping a DOM element back to a line of source code is the hardest part of automated
fixing. A11yPilot does not guess at it. It makes the build tell it.

1. Clone the repo at a pinned commit, and build it with a small Vite plugin. The plugin
   adds `data-a11y-src="file:line:col"` to every DOM JSX element, at compile time.
2. Serve that build, and re-scan the original scan's pages with the same `scan_page`
   function.
3. Each finding now carries the exact source line of its element, plus the chain of
   source lines of its ancestors. The ancestor chain matters for issues such as a missing
   `main` landmark, which are fixed in a parent component.

The tag is used only for analysis. The patch is applied to the untouched source, so the
attribute never reaches the user's code. When an element has no tag, the finding falls
back to its fingerprint (section 5). This happens for markup in `index.html`, or markup
injected outside JSX.

### 6.3 Grouper (deterministic, no LLM)
- Group by **source location**. Every finding that points at the same `file:line` is one
  root cause, however many pages it appears on. A shared component such as `Header.jsx`
  becomes one root cause, and one edit fixes every instance of it.
- Group contrast failures by **CSS custom property**. The recorded foreground colour is
  resolved to the `--token` that defines it, so one token can explain contrast failures
  across the whole site.
- Findings with no source location and no fingerprint match are marked `needs_human`.
  They are listed in the report and never guessed at.

### 6.4 Deterministic fixers (no LLM)
Some fixes have a single correct answer, so code computes them:

- **Contrast:** change the token's value along its lightness axis until it reaches at
  least 4.5:1 (or 3:1 for large text) against every recorded background colour. The
  change is the smallest one that passes. The ratio is computed with the WCAG formula,
  not estimated.
- **Page language:** add `lang` to `<html>` in `index.html`.

### 6.5 File remediator (LLM, one call per source file)
**Input:** one source file, plus every remaining root cause located in it. Each root
cause includes the rule, the WCAG criterion, the line, example HTML and axe's failure
summary.

**Output schema:**
`{edits: [{find, replace}], notes: [{root_cause_id, explanation, fixed | needs_human}]}`.

One call per file, rather than per root cause, has two benefits:

- **No conflicts.** Edits to the same file come from one answer, so they cannot overlap
  or contradict each other.
- **Fewer calls.** The number of calls equals the number of files with LLM-fixable
  issues. This matters because free tiers cap requests per day as well as per minute.

Code checks every edit before it is accepted:

- `find` occurs exactly once in the file at the pinned commit.
- The total change is within the line cap, and does not delete elements or text content.
- Rule-specific checks pass. For example, alt text must not be empty unless the image is
  decorative.

If an edit is rejected, the model gets one retry with the reason. If the retry is also
rejected, the affected root causes are marked `unfixable`.

**Alt text (optional):** Gemini Flash accepts images. For `image-alt` root causes, the
image can be sent with the prompt so the alt text describes what is really in it.

### 6.6 Verifier (deterministic)
1. Apply every accepted patch to a clean worktree at the pinned commit. Build it, serve
   it, and re-scan the original page list with the source-tag build, so findings can be
   compared by location.
2. Compare before and after. The diff key is **(page, rule, source location)**, with the
   fingerprint as the fallback:
   - **fixed**: the finding was present before and is absent now.
   - **regressed**: the finding is new.
   - **unchanged**: the finding was present before and is still present.
3. If the build fails or anything regressed, drop the patch most likely to blame. That is
   the patch whose file and lines are closest to the regressed elements' source
   locations, or the patch that touched the file where the build failed. Then rebuild and
   re-scan, for at most 5 rounds.
4. A root cause counts as `fixed` only if all its findings are gone in the final round.
   Store the diff and the per-root-cause table. These are the numbers the PR and the
   demo show.

### 6.7 Delivery
- **Patch:** `git diff` of the verified edits, available for download.
- **PR:** a branch named `a11ypilot/<fix-run-id>`. Step 3 moves to one commit per root
  cause, so a reviewer can drop any single fix. The PR body contains a table with the
  root cause, WCAG criterion, file and line, instances fixed and pages affected, followed
  by the *needs human review* list. Every number comes from the verification table.

---

## 7. Failure handling

| Failure | Detection | Response | Status |
|---|---|---|---|
| Worker process killed mid-page | Message stays unacknowledged (`acks_late`, `task_reject_on_worker_lost`) | Redis redelivers it after the 40 s visibility timeout. The task deletes the earlier attempt's findings and re-runs | Built |
| Duplicate delivery of a finished page | `page.status == "done"` at task start | No-op | Built |
| Page times out or errors | Soft time limit (30 s), exceptions | Retry up to 3 attempts with backoff of 2 s × attempt, then `failed`. The scan still completes | Built |
| Chromium crashes inside a worker | `browser.is_connected()` is false | Relaunch on the next job | Built |
| Concurrent workers overshoot `max_pages` | — | Scan row `SELECT … FOR UPDATE` and the unique `(scan_id, url)` constraint | Built |
| Scan URL or sub-request targets an internal network | DNS resolution check | Refused (API) or aborted (browser route) | Built |
| Redis restarts and loses messages | Pages stuck `running` or `queued` with no job | Reaper task on Celery beat, every 30 s: requeue pages `running` for longer than 2× the hard limit, and pages `queued` for longer than 2 min. The task is idempotent, so a false positive costs only a duplicate no-op. Redis AOF on | In progress |
| Postgres briefly unavailable | Connection error in a task | ➕ `autoretry_for` on DB errors with backoff. `pool_pre_ping` is already on | Planned |
| LLM 429 or 5xx | HTTP status | Token bucket prevents most of these. Otherwise back off, then move to the next provider. Circuit breaker per provider | Planned |
| All free quotas spent | Every provider is refusing | Computed fixes (contrast, lang) still go through. Files still waiting for a model call are marked `awaiting_model`, and the fix run becomes `partial`. It can resume later from the cache, with nothing lost | Planned |
| Invalid or hallucinated model output | Pydantic validation, edit validators | One repair retry, then `unfixable`. Never applied | Planned |
| Remediate worker dies mid-run | Message redelivered (`acks_late`) | Resume from the last stage recorded in Postgres | Planned |
| Patched site fails to build | Non-zero build exit | Drop the patch for the file named in the build error, rebuild (≤5 rounds) | Planned |
| A fix causes new violations | New (page, rule, source location) keys in the re-scan | Drop the most-suspected patch, then re-verify (≤5 rounds) | Planned |
| Source repo is unreachable or private without a token | `git clone` failure | Fix run `failed` with a clear message. Scan results are unaffected | Planned |

The demo includes a live kill test: `docker kill` one worker during a scan. The
dashboard then shows the page retried on another worker, `pages_failed = 0`, and the
same finding totals as a clean run.

---

## 8. Security

- **SSRF:** scan URLs and every browser sub-request are resolved and refused if they
  point at private, loopback, link-local, reserved or multicast addresses. The only
  exceptions are the hosts in `ALLOWED_PRIVATE_HOSTS`. Built.
- **Isolation:** browser workers run as the non-root `pwuser`, with a fresh context for
  each page and per-container memory and CPU limits. Built.
- **Untrusted build code:** the source-mapping and verify stages run the target repo's `npm` scripts, which is
  arbitrary code. Install and build run in the `builder` container (`backend/app/builder.py`):
  no network interface, no secrets, a read-only root file system, and a different user than
  its server. Source goes in and the built site comes out as tar files over a Unix socket;
  links in the result are dropped. Package downloads go through the SSRF guard. Steps have a
  time cap and the container has resource limits. The sandbox shares the host's kernel, so
  the public demo still limits fixing to an allow-list of repositories. Built.
- **Known limit:** Chromium runs without its own sandbox inside the browser worker, and that
  container can reach Postgres and Redis. A page with a working Chromium exploit could too.
- **Prompt injection from page content:** page HTML and source code go into prompts as
  data. The model can only return schema-shaped JSON. Its edits are limited to the files
  that the deterministic grouper chose, and are checked by code. The model has no tools.
- **Secrets:** the GitHub token and model keys are environment variables, available
  only to the API and agent containers. The token is fine-grained and scoped to one
  repository.

---

## 9. Scalability plan

### 9.1 How each stage scales

| Stage | Unit of work | Scales with | Bottleneck to watch |
|---|---|---|---|
| Crawl and scan | 1 page | Browser workers (≈1 vCPU and 1 GB each) | Host CPU. The crawl frontier is narrow early in a crawl (only the home page is known at first). The scan row lock taken when inserting links. The target site's capacity |
| Source map and group | 1 fix run | Remediate containers | One instrumented build plus one re-scan of the scan's pages |
| Remediate | 1 source file | **Capped by model rate limits**, not hardware | Free-tier requests per minute **and per day**. One call per file keeps calls at about the number of files with LLM-fixable issues, not the number of findings. Contrast and lang fixes need no calls |
| Verify | 1 fix run | Remediate containers | Build time of the target project × rounds (≤5) |

The crawl stage is the one that scales with workers. The remediation stage scales with
grouping, computed fixes and caching, not with hardware, because the free model tiers
set a fixed number of requests per minute and per day. The write-up states this openly.

### 9.2 Beyond one host
Workers hold no state, so moving past one VM requires no code changes:

- Point more worker hosts at the same Redis and Postgres.
- Move Postgres and Redis to managed services, and autoscale workers on `pages` queue
  depth (for example, KEDA on Kubernetes).
- Add a per-origin concurrency cap (a Redis semaphore) before scanning third-party
  sites, so a large pool cannot overload one site.
- At high volume, partition `findings` by scan, and keep live progress counters in Redis
  instead of running `COUNT(*)` on `pages`.

### 9.3 Benchmark protocol (1, 4 and 8 workers)

**Setup**

- **Target:** BrightCart with a benchmark catalogue large enough that every run does the
  same work. ➕ Add a `CATALOG_SIZE` build argument so the site generates enough product
  and blog pages, then use `max_pages = 150`. This gives the 8-worker run enough work to
  show steady-state throughput.
- **Host:** one machine, the same for all runs. Record its vCPU count and RAM with the
  results.
- **Procedure:** for each N in {1, 4, 8}, run `docker compose up -d --scale worker=N`,
  wait until N workers answer the ping, flush the Redis queue, then do 3 runs. Report the
  median, and show the min and max.
- **Automation:** ➕ `scripts/bench.py` starts the scan, polls until it finishes, pulls
  `/api/scans/{id}` and `metrics.json`, samples `docker stats` every 2 s, and writes
  `bench/results.json` and a Markdown table.

**What to measure.** Everything except host CPU and RAM is already recorded per page in
Postgres.

| Metric | Source | Why |
|---|---|---|
| Wall-clock crawl time (`elapsed_s`) | scan `started_at` → `finished_at` | Headline speed |
| Throughput (`pages_per_s`) | pages done ÷ elapsed | Headline scaling |
| Speedup S(N) = T(1) / T(N) and efficiency S(N) / N | derived | Shows how close to linear the scaling is |
| Mean and p95 page scan time | `pages.duration_ms` | Should stay flat as N grows. If it rises, workers are contending for CPU |
| Mean queue wait | `started_at − queued_at` | Falls as workers are added, until the frontier runs out of pages |
| Per-worker page counts | `pages.worker` | Load balance (`prefetch_multiplier = 1`) |
| Retries and failed pages | `attempts`, `status` | Reliability under load |
| Findings total and per rule | `findings` | **Correctness check:** must be the same for every N |
| Host CPU % and RAM | `docker stats` | Explains where scaling stops |
| Kill test (4 workers) | kill 1 worker mid-run | `pages_failed = 0`, `retried_pages ≥ 1`, findings equal to the baseline |

**Agent-stage metrics, recorded per fix run:** root causes; findings covered; LLM calls
(total, cached, by provider); tokens in and out; mean call latency; edits proposed,
accepted and rejected; build time; findings fixed, unchanged and regressed; and root
causes fixed, needing a human, and unfixable.

### 9.4 Results

Filled in only from `bench/results.json`. Blank until measured.

| Workers | Pages | Elapsed (s) | Pages/s | Speedup | Efficiency | Mean page (ms) | p95 page (ms) | Mean queue wait (ms) | Retries | Failed | Findings |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | | | | 1.0 | 1.0 | | | | | | |
| 4 | | | | | | | | | | | |
| 8 | | | | | | | | | | | |

Host: _to record_ · Runs per row: 3 (median shown)

---

## 10. Deployment

Production uses the same `docker-compose.yml` as development, on one VM, with Caddy in
front for TLS. The services are:

- `postgres`, `redis` (AOF on)
- `api`
- `worker` (×N)
- ➕ `remediate`
- `builder` (installs and builds projects under repair, no network)
- ➕ `beat` (reaper)
- `frontend`
- `sample-site`

Secrets go in a `.env` file on the VM. A public demo instance limits `max_pages`, the
scan rate per IP, and fixing to allow-listed repositories.

**Open decision: hosting.** The host has not been chosen yet. Any host must meet these
requirements:

- About 1 vCPU and 1 GB of RAM for each browser worker, so 8 workers need roughly 8 vCPU
  and 8 GB.
- Services that stay running. A free tier that caps a service at 0.5 GB of RAM or puts
  it to sleep when idle cannot run Chromium workers.
- Docker Compose, or an equivalent way to run several services that share Redis and
  Postgres.

The options under consideration are:

- **A single VM.** Examples are a free-tier cloud VM, or one paid for with student
  credits. This needs no changes, because the same `docker-compose.yml` is used.
- **A managed platform such as Railway.** Each service is deployed separately, and
  billing is by usage.

The benchmark host in section 9.3 is recorded separately and can differ from the demo
host.

---

## 11. Roadmap

**Hackathon week (to Dec 7)**

1. ✅ Distributed crawl and scan, interaction scanning, crash recovery, measured
   metrics, dashboard, sample site.
2. **Step 2, in progress:** the reaper and Redis AOF, source-tag mapping, the LLM
   gateway, the Grouper, computed fixes, the file remediator and the Verifier, with
   patch download.
3. **Step 3:** one PR commit per root cause, the benchmark catalogue and `bench.py`. Run
   the 1/4/8 benchmark and fill in section 9.4.
4. Deployment, README and the demo video.

**After the hackathon**

- **CI mode:** a GitHub Action that scans a preview deploy for each PR and comments with
  new violations only. This uses fingerprints compared against the main branch.
- **More checks than axe:** keyboard traversal (focus order, focus traps, visible focus)
  driven by Playwright, and screen-reader name checks through the accessibility tree.
- **Source mapping beyond Vite and React:** equivalent build plugins for webpack,
  Next.js, Vue and Svelte. Server-rendered templates would need their own approach.
- **Authenticated crawling:** stored login scripts per site, run inside the isolated
  context.
- **Regression memory:** fixes accepted by reviewers become few-shot examples for the
  file remediator in the same repo.
- **Multi-host autoscaling:** workers on Kubernetes with KEDA on queue depth, a per-origin
  politeness cap, and managed Postgres and Redis.
- **Self-hosted model option:** a local open-weights model behind the same gateway, for
  private code that must not go to a free hosted tier.
