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
| LLM | `gemini-3.5-flash` → `gemini-3.1-flash-lite` → Groq → OpenRouter free models | All free tiers. One thin adapter, JSON output validated against Pydantic schemas |
| Agents | Plain Python Celery tasks with a Postgres state machine | No agent framework. Each step is inspectable, retryable and testable on its own |
| Source edits | git + validated search-and-replace edits | Every change is a reviewable diff. Nothing is regenerated wholesale |
| Verification build | Node 22 inside a dedicated verify worker | Builds the patched site exactly as the project's own build does |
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

    subgraph AP["queue: agents"]
        G[Grouper]
        A[Analyst]
        M[Remediator]
    end
    R --> G --> A --> M
    A & M <-->|JSON, cached| LLM[LLM gateway<br/>Gemini → Groq → OpenRouter]

    subgraph VP["queue: verify"]
        V[Verifier<br/>build + serve + re-scan]
    end
    M -->|validated edits| V
    V -->|before/after diff| PG
    V -->|patch / PR| GH[GitHub]

    T[Target site] -.->|HTTP, SSRF-guarded| W1
    REPO[Source repo] -.->|git clone| G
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

### 4.3 Agent workers (planned)
These run on the `agents` queue in the same image. They are I/O-bound (LLM calls,
`git`, `ripgrep`), so they can run with higher Celery concurrency. See
[section 6](#6-agent-design).

### 4.4 Verify worker (planned)
This runs on the `verify` queue, in an image based on the backend image with Node 22
added. It applies edits in a scratch git worktree, runs the project's install and build,
serves the build on a local port, and re-scans the same page list with the same scanner
code. Concurrency is 1 per container, because builds are CPU-heavy.

### 4.5 LLM gateway (planned)
`backend/app/llm.py` is the only module that talks to a model.

- **Provider chain:** `gemini-3.5-flash` → `gemini-3.1-flash-lite` → Groq → OpenRouter
  free models. A provider is skipped while its circuit breaker is open: after 3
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
        json source_candidates
        string file
        string explanation
        string status "pending|fixed|unfixable|needs_human|reverted"
    }
    EDITS {
        int id "➕"
        string file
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

**Finding fingerprint** (➕, needed by both grouping and verification):
`sha1(rule_id | page path | normalised selector | element skeleton)`.

- The normalised selector drops `:nth-child()` and `:nth-of-type()` indexes.
- The element skeleton is the tag name, the sorted class list and the sorted attribute
  names, with text and attribute values removed. Exceptions are `src`, `href` and
  `type`, whose values are kept.

This keeps the identity stable when a fix adds an attribute, such as `alt`, or when a
sibling element appears.

---

## 6. Agent design

The pipeline is a fixed sequence of stages. Each stage is deterministic where it can be,
and calls a model only where judgement or language is needed. The model never runs
shell commands and never writes files directly. It returns JSON, and code decides what
happens next.

```mermaid
sequenceDiagram
    autonumber
    participant D as Dashboard
    participant API
    participant G as Grouper
    participant A as Analyst (LLM)
    participant M as Remediator (LLM)
    participant V as Verifier
    participant GH as GitHub

    D->>API: POST /scans/{id}/fix
    API->>G: fix_run queued
    G->>G: clone repo @ commit, fingerprint findings,<br/>cluster, locate source with ripgrep
    loop each root cause (parallel, rate-limited)
        G->>A: group + candidate source snippets
        A-->>G: {file, span, explanation, strategy, confidence}
        G->>M: group + exact file span
        M-->>G: {edits:[{file, find, replace}]}
        G->>G: validate edits (exact-once match, allowed file, size cap)
    end
    G->>V: all valid edits
    V->>V: apply → install → build → serve → re-scan same pages
    V->>V: diff fingerprints; revert root causes that regress; re-verify (≤2 rounds)
    V-->>API: verification + patch
    D->>API: open PR
    API->>GH: branch, commit, PR with evidence table
```

### 6.1 Fix run state machine

```
queued → grouping → analysing → remediating → verifying → ready | partial | failed
                                                     ↘ (regressions) → verifying (round 2)
```

Each task advances the run with the same pattern the crawler uses in `_maybe_finish`.
When the last sibling task finishes, it moves the run to the next state under a row
lock. This means there is no separate orchestrator process that could die.

### 6.2 Grouper (deterministic, no LLM)
Input: the scan's violations (not *needs review* items). Output: root-cause groups with
source candidates.

1. **Cluster by rule-specific keys.**
   - `color-contrast`: (foreground colour, background colour). axe's `data` already
     holds `fgColor` and `bgColor`. Then the colour hex is searched for in CSS files to
     find the design token or rule that defines it.
   - `image-alt`, `role-img-alt`: the image `src` basename. This becomes a component if
     the same markup appears on several pages.
   - `label`, `button-name`, `link-name`: the element skeleton.
   - `html-has-lang`, `landmark-one-main`, `region`, `page-has-heading-one`: a single
     group for each site, usually in `index.html` or the layout component.
   - `heading-order`: (page template, heading level jump).
   - Default: (rule, element skeleton).
2. **Locate the source.** Extract anchors from the element: class names, literal text,
   `src`, `aria-*`, `placeholder`, `name`, `id`. Search the repo with ripgrep, limited to
   `src/`, `public/`, `index.html` and style files. Rank files by how many distinct
   anchors they contain. Keep the top 3 candidates, each with a span of up to 60 lines.
3. **Shared components win.** If the same skeleton appears on many pages and resolves to
   one component file, it is one root cause. This is the main source of leverage: one
   edit fixes every instance.

Groups with no source candidate are marked `needs_human` and listed in the report. They
are never guessed at.

### 6.3 Analyst (LLM, one call per group)
**Input:** the rule ID, help text and WCAG criterion; up to 5 example instances (HTML,
selector, failure summary, colours); and the candidate source spans.

**Output schema:**
`{file, start_line, end_line, explanation, strategy, confidence: 0..1, unfixable_reason?}`.

- The output must name one of the candidate files. Any other answer is rejected.
- If `confidence` is below 0.5, or `unfixable_reason` is set, the group is marked
  `needs_human`. One example is alt text for an image whose meaning cannot be inferred.

### 6.4 Remediator (LLM, one call per group)
**Input:** the Analyst output and the exact file span.

**Output schema:** `{edits: [{file, find, replace}], notes}`.

Code checks every edit before it is accepted:

- `find` occurs exactly once in the file at the pinned commit.
- The file is the one the Analyst chose, or a style file for token changes.
- The change is under 40 lines in total, and does not delete elements or text content.
- Rule-specific checks pass. Contrast changes must reach at least 4.5:1, or 3:1 for large
  text, computed in code from the new colour and the recorded background colour.
  Alt-text edits must not be empty unless the image is decorative.

If an edit is rejected, the Remediator gets one retry with the reason. If the retry is
also rejected, the group is marked `unfixable`.

**Alt text (planned, optional):** Gemini Flash accepts images. For `image-alt` groups,
the image is sent with the prompt so the alt text describes what is really in it.

### 6.5 Verifier (deterministic)
1. Create a scratch worktree at the pinned commit and apply every accepted edit.
2. Run `npm ci` and `npm run build`, with a time cap. If the build fails, bisect by root
   cause (apply half the groups, build again) to find the breaking group, and revert it.
3. Serve the build on an ephemeral port inside the verify container. Re-scan the original
   list of pages from the scan, without link discovery, using the same `scan_page`
   function.
4. Compare fingerprints before and after:
   - **fixed**: the finding was present before and is absent now.
   - **regressed**: the finding is new, on any page.
   - **unchanged**: the finding was present before and is still present.
5. A root cause is `fixed` only if all its findings are gone and it caused no
   regressions. Regressions are attributed by file and element. Groups that regress are
   reverted and the run is verified again, for at most 2 rounds.
6. Store the diff and the per-root-cause table. These are the numbers the PR and the
   demo show.

### 6.6 Delivery
- **Patch:** `git diff` of the verified edits, available for download.
- **PR:** a branch named `a11ypilot/<fix-run-id>` and one commit per root cause, so a
  reviewer can drop any single fix. The PR body contains a table with the root cause,
  WCAG criterion, files, instances fixed and pages affected, followed by the
  *needs human review* list. Every number comes from the verification table.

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
| Redis restarts and loses messages | Pages stuck `running` or `queued` with no job | ➕ Reaper task on Celery beat, every 30 s: requeue pages `running` for longer than 2× the hard limit, and pages `queued` for longer than 2 min. The task is idempotent, so a false positive costs only a duplicate no-op. Enable Redis AOF | Planned |
| Postgres briefly unavailable | Connection error in a task | ➕ `autoretry_for` on DB errors with backoff. `pool_pre_ping` is already on | Planned |
| LLM 429 or 5xx | HTTP status | Token bucket prevents most of these. Otherwise back off, then move to the next provider. Circuit breaker per provider | Planned |
| All free quotas spent | Every provider is refusing | Root cause moves to `awaiting_model`. Fix run becomes `partial`. Resume from cache later, with nothing lost | Planned |
| Invalid or hallucinated model output | Pydantic validation, edit validators | One repair retry, then `unfixable`. Never applied | Planned |
| Patched site fails to build | Non-zero build exit | Bisect by root cause, revert the breaking group | Planned |
| A fix causes new violations | New fingerprints in the re-scan | Revert that root cause and verify again (≤2 rounds) | Planned |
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
- **Untrusted build code:** the verify step runs the target repo's `npm` scripts, which is
  arbitrary code. It runs in its own container with no secrets mounted (no GitHub token,
  no LLM keys), a time cap, and resource limits. In the public demo, fixing is limited to
  an allow-list of repositories.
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
| Group | 1 fix run | — (fast, in-memory) | Repo size for ripgrep |
| Analyse and remediate | 1 root cause | Agent concurrency, **capped by model rate limits** | Free-tier requests per minute. Grouping keeps calls at about 2 × root causes, not × findings |
| Verify | 1 fix run | Verify containers | Build time of the target project |

The crawl stage is the one that scales with workers. The agent stage scales with
grouping and caching, not with hardware, because the free model tiers set a fixed
number of requests per minute. The write-up states this openly.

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
- ➕ `agent`
- ➕ `verify`
- ➕ `beat` (reaper)
- `frontend`
- `sample-site`

Secrets go in a `.env` file on the VM. A public demo instance limits `max_pages`, the
scan rate per IP, and fixing to allow-listed repositories.

The choice of host is still open (see the project thread). Chromium workers need about
1 GB of RAM each. That rules out free tiers that cap a service at 0.5 GB and sleep it
when idle.

---

## 11. Roadmap

**Hackathon week (to Dec 7)**

1. ✅ Distributed crawl and scan, interaction scanning, crash recovery, measured
   metrics, dashboard, sample site.
2. Fingerprints, the reaper, the benchmark catalogue and `bench.py`. Run the 1/4/8
   benchmark and fill in section 9.4.
3. LLM gateway, Grouper, Analyst and Remediator, with the dashboard root-cause view.
4. Verifier (build, serve, re-scan, diff, revert) and patch download.
5. PR delivery, deployment, README, and the demo video.

**After the hackathon**

- **CI mode:** a GitHub Action that scans a preview deploy for each PR and comments with
  new violations only. This uses fingerprints compared against the main branch.
- **More checks than axe:** keyboard traversal (focus order, focus traps, visible focus)
  driven by Playwright, and screen-reader name checks through the accessibility tree.
- **Framework-aware source mapping:** React dev-build source locations and Vue and
  Svelte component metadata, to replace text-anchor search where they are available.
- **Authenticated crawling:** stored login scripts per site, run inside the isolated
  context.
- **Regression memory:** fixes accepted by reviewers become few-shot examples for the
  Remediator in the same repo.
- **Multi-host autoscaling:** workers on Kubernetes with KEDA on queue depth, a per-origin
  politeness cap, and managed Postgres and Redis.
- **Self-hosted model option:** a local open-weights model behind the same gateway, for
  private code that must not go to a free hosted tier.
