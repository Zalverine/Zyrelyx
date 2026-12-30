# A11yPilot architecture

A11yPilot takes a running website and its source code. It finds accessibility failures in a
real browser, traces each one to the line of code that causes it, writes fixes, rebuilds the
site, scans it again, and keeps only the patches that removed failures without adding new ones.

This document describes the code in this repository as it is. Ideas that are not built are
listed only in [section 11](#11-not-built-yet). Every number comes from a recorded run, and the
raw results are in [`bench/`](bench).

**Contents:** [1 Design in brief](#1-design-in-brief) ·
[2 System overview](#2-system-overview) · [3 Crawl and scan](#3-crawl-and-scan) ·
[4 The four agents](#4-the-four-agents) · [5 Model gateway](#5-model-gateway) ·
[6 State](#6-state) · [7 Failure handling](#7-failure-handling) ·
[8 Security and guardrails](#8-security-and-guardrails) ·
[9 Scaling, measured](#9-scaling-measured) · [10 Deployment](#10-deployment) ·
[11 Not built yet](#11-not-built-yet)

---

## 1. Design in brief

Four decisions shape the system.

1. **The verifier decides, not the model.** A patch counts only after the patched project has
   been rebuilt and re-scanned. The model's own confidence never marks a patch as working.
2. **The build says where a bug lives.** A build plugin tags every DOM element written in JSX
   with its file, line and column, so a failing element on a page points at its source. Nothing
   is found by text search or guessed by a model.
3. **Code does what code can do.** Clustering, contrast maths, page language, source mapping and
   verification make no model calls. The model gets one call per source file, for the fixes that
   need language or judgement.
4. **A person approves words and structure.** Computed fixes apply automatically once verified.
   Labels, alt text and landmark changes wait for a click, because a scanner can tell that a
   label exists but not that it is right.

There is no agent framework. The agents are stages of one state machine, with typed inputs and
outputs, and the model has no tools: it returns JSON, and code decides what happens next.

### Stack

| Layer | Choice | Why |
|---|---|---|
| API | FastAPI, Python | Typed request models and generated OpenAPI docs |
| Queue | Celery on Redis 7 (append-only file on) | Late acknowledgement and a visibility timeout make crash recovery a broker feature |
| State | PostgreSQL 16, SQLAlchemy 2 | Row locks and unique constraints keep concurrent workers correct |
| Scanning | Playwright (Chromium), axe-core 4.11 | Pages are scanned as rendered, after JavaScript has run |
| Source mapping | A Vite plugin using the project's own Babel, or ours if it has none | Exact file, line and column for each JSX element |
| Models | Gemini Flash models, then Groq, then OpenRouter | Free tiers only, behind one interface |
| Dashboard | React 18, Vite, Tailwind | Live crawl, agent stages, diffs, approvals |
| Packaging | Docker Compose, Caddy | One command; `--scale worker=N` adds browser workers |

---

## 2. System overview

```mermaid
flowchart LR
    U[Dashboard] -->|REST /api| API[FastAPI]
    API --> PG[(Postgres)]
    API -->|enqueue| R[(Redis)]

    subgraph BP["queue: pages, N browser workers"]
        W1[Worker 1<br/>Playwright + axe]
        WN[Worker N]
    end
    R --> W1 & WN
    W1 & WN -->|findings| PG
    W1 & WN -->|new links become new jobs| R

    subgraph RQ["queue: remediate, one fix worker"]
        A[Analysis<br/>tagged build + re-scan]
        C[Root cause<br/>cluster by what must change]
        F[Remediation<br/>computed fixes, then model]
        V[Verification<br/>rebuild + re-scan + compare]
        A --> C --> F --> V
        V -->|reject the patch at fault,<br/>until a round is clean| V
    end
    RQ <-->|source in,<br/>built site out| B[Builder<br/>no network, no keys]
    R --> A
    F <-->|JSON, cached| LLM[Model gateway<br/>Gemini → Groq → OpenRouter]
    V -->|verified patches| PG
    API -->|patch file or pull request| OUT[git apply / GitHub]
```

| Process | Code | Role |
|---|---|---|
| `api` | `backend/app/main.py` | Validates input, enqueues work, serves results, exports patches, opens pull requests |
| `worker` × N | `tasks.py`, `scanner.py` | Scans one page per job; holds one Chromium |
| `remediator` | `agents.py`, `workspace.py`, `llm.py` | Runs fix runs, one at a time; also runs the scheduler for the stale-page reaper |
| `builder` | `builder.py` | Installs and builds the project under repair, with no network and no keys |
| `frontend` | `frontend/src` | Dashboard, served by nginx |
| `sample-site` | `sample-site/` | BrightCart, a shop with deliberate accessibility defects |

---

## 3. Crawl and scan

One Celery job scans one page.

1. Mark the page `running`, count the attempt, and delete findings from any earlier attempt, so
   a retry never counts twice.
2. Open the page in a fresh browser context and wait for it to load.
3. Run axe-core with the WCAG 2.0, 2.1 and 2.2 A and AA rules plus best practices. Keep
   violations, and keep "incomplete" results separately as *needs human review*.
4. Open up to 4 menus, dialogs and disclosures, and run axe again after each one. Failing
   elements are marked in the live DOM, so a known failure whose CSS selector shifted is not
   reported as new.
5. Lock the scan row, save the findings, and insert new same-origin links up to `max_pages`. A
   unique constraint on (scan, URL) removes duplicates.
6. Enqueue the new pages. When no page is queued or running, the scan is done.

**Sharing the workers.** Each page job has a queue priority set by its place in its own scan. The
first page of every scan goes first, then every scan's next few pages, and so on, so a new small scan
is not stuck behind a large one. Once two pages of a scan have each taken over 10 s, its other pages
wait until no other scan needs a worker, and they get one try instead of three.

Every worker takes the scan-row lock first and in the same mode (`FOR NO KEY UPDATE`). An
earlier version took it after inserting findings, and workers saving at the same moment could
deadlock on the foreign key.

---

## 4. The four agents

A fix run is one task that moves through persisted stages:

```
queued → preparing → baseline → analysing → clustering → remediating → verifying → done | failed
```

Each stage appends to an event log on the run, which the dashboard shows live.

```mermaid
sequenceDiagram
    autonumber
    participant D as Dashboard
    participant An as Analysis
    participant Rc as Root cause
    participant Re as Remediation
    participant M as Model gateway
    participant Ve as Verification

    D->>An: start fix run
    An->>An: copy or clone source, npm ci, tagged build
    An->>An: re-scan representative pages
    An->>Rc: findings with file:line:col and ancestor chain
    Rc->>Re: root causes
    Re->>Re: compute contrast and language fixes
    loop each source file with root causes left
        Re->>M: numbered file, root causes, screenshots
        M-->>Re: find/replace edits, or a question for a person
    end
    Re->>Ve: patches that apply cleanly
    loop until a round is clean
        Ve->>Ve: apply, rebuild, re-scan, compare
        Ve->>Ve: build, page or count worse? reject that patch
    end
    Ve-->>D: before and after per root cause
    D->>D: person approves or rejects
```

### 4.1 Analysis (no model)

The project is built with its own Vite configuration plus one plugin that adds
`data-a11y-src="file:line:col"` to every DOM element in JSX. That build is served locally and
re-scanned with the same scanner as the crawl. Each finding then carries its source line and its
ancestors' lines. The ancestors matter for problems fixed in a parent, such as a missing `main`.
The tags exist only in this throwaway build and never reach a patch.

Component libraries render elements that have no JSX in the project. So each component the project
uses also gets a mark with its place, under a symbol in its props, where neither React nor the
library looks. From an element without a tag, the scanner walks up React's own tree to the nearest
mark: the line that used the component.

On the sample shop, 523 of 553 violations (95%) mapped to a source line. The rest sit on markup
outside JSX, such as `<html>` in `index.html`, and are matched by a fingerprint of the rule, page,
position-free selector and element skeleton.

Pages built from one template share their source, so a run scans at most 3 pages per template
(`/products/:id`) and 60 in total.

### 4.2 Root cause (no model)

Findings are grouped by what has to change:

| Failure | Grouped by |
|---|---|
| Colour contrast | The CSS custom property that defines the failing colour |
| Content outside landmarks | The outermost wrapper element |
| Page language | The root HTML file |
| Everything else | Rule family and source file |

On the sample shop, 553 violations on 15 pages become 22 root causes. One token, `--color-muted`,
explains 217 of them.

### 4.3 Remediation (computed first, then one model call per file)

- **Contrast** is computed. The token's lightness moves in small steps, with hue and saturation
  kept, until it meets the required ratio against every background it was found on. If it is used
  on both light and dark backgrounds, no single value works, and the item goes to a person.
- **Page language** is computed. `lang="en"` is added to `<html>`, and the explanation tells the
  reviewer to change the code if the site is in another language.
- **Everything else** goes to the model, one call per source file, covering every root cause in
  it. That keeps edits to a file consistent and makes the number of calls follow the number of
  files, not the number of failures. Screenshots of failing images are attached.

The model returns find/replace pairs. Code applies them, and only if:

- `find` occurs exactly once in the file;
- the edit is to the file the model was asked about, because the file name comes from code;
- the target still exists after earlier patches. If an earlier patch already made the change, the
  root cause is folded into that patch. If it changed the surrounding code, the edit is rebased.

A patch that uses a CSS class no stylesheet defines is flagged for the reviewer. When the source
does not show what a link or image is for, the prompt tells the model to ask instead of guessing,
and that question goes to a person.

### 4.4 Verification (no model)

1. Apply all patches to a clean copy, rebuild, and re-scan the same pages.
2. If the build breaks, find the patch at fault and reject it. The build error usually names the
   file. If several patches edit that file, or no file is named, a binary search finds the patch.
3. Check that every page still shows what it showed. A page that crashes, shrinks, or loses images,
   links, buttons or fields has no failures to report, and would otherwise look fixed.
4. Compare failures as multisets keyed by page, rule and source location. Contrast failures also
   include the two colours, so swapping one failing colour for another is still a failure. Source
   positions in the patched build are first mapped back to the original code, so a patch that adds a
   line does not make the failures below it look both fixed and new.
5. When a page is damaged or gains a failure, find the patch responsible. If the element's source
   names one patch, that is the one. Otherwise, a binary search over the patches finds it. Reject
   it and start again.
6. Reject patches that removed no failure, and scan once more without them.

This repeats until a round is clean, for at most 10 minutes. The reported count is therefore a scan
of exactly the accepted patches. Each one is `verified` (all its failures gone) or `partial` (some
gone). If no clean round is reached in time, no patch is accepted.

### 4.5 Tiers and delivery

| Tier | What | What happens |
|---|---|---|
| Safe | Computed and verified | Accepted automatically |
| Approve | Verified model patches | Wait for a person |
| Human | No patch, a rejected patch, or an open question | Listed with the reason |

Accepted patches download as one unified diff for `git apply`. They can also be opened as a GitHub
pull request, with one commit per root cause on top of the exact commit that was analysed, so a
reviewer can drop a single fix. A patch written on top of one that was not accepted is left out and
named. The pull request path is tested end to end against a local stand-in for the GitHub API over
real Git repositories. It has not been used on github.com, and it is switched off on the public demo.

---

## 5. Model gateway

`backend/app/llm.py` is the only module that talks to a model.

- **Failover.** Providers are tried in order: Gemini, Groq, OpenRouter, using whichever keys are
  set. Inside Gemini, five Flash models are tried in turn, because each has its own free quota.
- **Remembering what is busy.** A model that is overloaded or takes longer than 45 s moves to the
  back of the list for two minutes. A model with no quota left, or that is not available to the
  key, is skipped for an hour.
- **Cache.** Answers are stored under a hash of the system prompt, prompt and images. Repeating a
  run on unchanged code needs no new calls.
- **Pacing and budgets.** Calls to a provider are spaced out. One question starts no new request
  after 150 s, so models that hang cannot hold the fix worker. A run stops asking after 15 minutes
  of model time or three failed files in a row, and lists the skipped files.
- **Log.** Model requests are written to `llm_calls` with provider, model, latency, cache hit and
  error.

With no key at all, the loop still runs with computed fixes only. On the sample shop that takes
553 violations to 303, without a model.

Free-tier prompts may be used by providers to improve their products, so do not run private code
through free keys.

---

## 6. State

```mermaid
erDiagram
    SCANS ||--o{ PAGES : has
    PAGES ||--o{ FINDINGS : has
    SCANS ||--o{ REMEDIATION_RUNS : "fixed by"
    REMEDIATION_RUNS ||--o{ ROOT_CAUSES : groups

    SCANS {
        string id
        string target_url
        int max_pages
        string status
    }
    PAGES {
        string url "unique per scan"
        string status
        int attempts
        string worker
        datetime queued_at
        datetime started_at
        datetime finished_at
    }
    FINDINGS {
        string rule_id
        string kind "violation or review"
        string state "initial or interaction"
        json target
        json data
    }
    REMEDIATION_RUNS {
        string stage
        json events "agent log"
        json stats "baseline, model, verification"
    }
    ROOT_CAUSES {
        string family
        string tier
        json edits
        string diff
        string status
        string decision
        json verification "before and after"
    }
```

Two more tables, `llm_cache` and `llm_calls`, belong to the model gateway. A third, `owners`, records
which browser started a scan or fix run (section 8). Browser workers keep
nothing between jobs. The fix worker keeps source copies on a volume shared with the API, which
reads them to build patch files. Dashboard metrics are computed from the timestamps above.

---

## 7. Failure handling

| Failure | What happens |
|---|---|
| Browser worker killed mid-page | The job was not acknowledged, so Redis gives it to another worker once a 40 s timeout has passed; workers look for such jobs about every 10 s. Findings from the lost attempt are deleted first. A reaper also requeues pages left `running` for 90 s |
| Worker dies after saving a page, before enqueuing its links | The reaper requeues pages that wait 2 minutes while the queue is empty |
| A page that kills its worker every time | Given up after 3 attempts |
| The same page delivered twice | A page already `done` is skipped |
| Page error or timeout | Up to 3 attempts with growing delays (one on a site with very slow pages), then marked `failed` with a readable reason; the crawl carries on |
| A page script that never ends, or a Chromium crash | That browser is killed and replaced; the worker carries on |
| Error pages (403, 404, 500) | Recorded as failed pages, not scored as the site. A scan that read no page is `failed`, not "0 violations" |
| Database deadlock while saving | The transaction rolls back and is tried up to 3 times |
| Model busy or slow | Next model, then next provider; three passes in all, then the file is listed for a person |
| Model key missing or rejected, or today's quota used up | No pointless retries. The dashboard says which it is, and computed fixes still run |
| Unusable model answer | An answer in the wrong shape goes to the next model and is not cached. An edit whose target is missing or ambiguous is never applied |
| A patch breaks the build or a page, or adds failures | That patch is rejected and the others are verified without it |
| Fix run raises an error | The run is marked `failed` with the reason; scan results are untouched |
| A waiting fix run is delivered twice | It runs once: a run that has left `queued` is not started again |
| The build container is missing or restarts | The run is marked `failed`. It never falls back to building in the fix worker |
| Fix worker restarts mid-run | The run is marked `failed`, so it can be started again |

In a real Gemini run on Dec 6, one patch left a `<label>` unclosed and broke the build, and another
added landmark failures. Both were rejected, and 18 patches were kept.

**Known gap:** a fix run does not resume where it stopped. It has to be started again, although
cached model answers are reused.

---

## 8. Security and guardrails

- **Requests to internal networks.** Chromium has no direct network access. Every connection,
  including redirects and WebSockets, goes through a small proxy in the worker
  (`backend/app/netguard.py`). It resolves the name, refuses any address that is not on the public
  internet, and connects to the address it checked, so a second DNS answer cannot change the
  target. The bundled shop is on an allow-list.
- **Isolation.** Containers for the workers run as a non-root user with memory and CPU limits.
  Each page gets a fresh browser context. Browser workers are given no keys.
- **Code under repair.** Installing and building a project runs its code. This happens only in the
  `builder` container (`backend/app/builder.py`), which has no network interface, no keys, no access
  to other runs' files, a read-only root file system, and a separate user for project code. Source
  goes in and the built site comes out as tar files over a Unix socket, and links in the result are
  dropped. npm downloads leave through the same guard as the scanner, with no private host allowed.
  Install scripts are off, steps have time limits, and whatever a step leaves running is killed.
- **Model output.** The model has no tools and cannot choose files or run commands. Page HTML and
  source code reach it as data, and its edits go through the checks in section 4.
- **Public demo.** Fixes run only on the bundled shop, pull requests are off, scans are capped at
  100 pages, and there are limits of 20 unfinished scans and 5 unfinished fix runs in total, and of 2
  scans and 1 fix run per visitor. Only the browser
  that started a scan or fix run can cancel it or decide on its patches. The browser keeps a random
  id and the database stores only its hash.

**Known limits**

- The build container shares the host's kernel, and project code can reach the public internet
  through the guard, because npm needs it. The public demo therefore still repairs only its own shop.
- Chromium runs without its own sandbox inside the worker containers, which can reach Postgres and
  Redis. A page with a working Chromium exploit could reach them too.
- There are no user accounts. The browser id above is not a login: anyone with the demo link can
  start scans and read every result, and clearing the browser's storage gives up control of a run.

---

## 9. Scaling, measured

`scripts/bench.py` measured the crawl on Dec 3, 2026, on one laptop (16 logical CPUs, Docker
Desktop on WSL2) against the sample shop with 200 products. Each worker had 1 CPU, 1 GiB and one
page at a time. Each row is the mean of 3 runs after a discarded warm-up.

The crawler has since gained the network guard and page checks, which made a page about 10% slower
in a side-by-side test (1.46 s against 1.32 s). The benchmark has not been repeated.

| Workers | Pages | Elapsed (s) | Pages/s | Speed-up | Efficiency | Mean page (ms) | p95 page (ms) | Failed | Violations per run |
|---|---|---|---|---|---|---|---|---|---|
| 1 | 212 | 328.3 | 0.65 | 1.00x | 100% | 1521 | 1751 | 0 | 9,594 |
| 4 | 212 | 95.9 | 2.21 | 3.42x | 85% | 1743 | 2070 | 0 | 9,594 |
| 8 | 212 | 71.4 | 2.97 | 4.59x | 57% | 2450 | 3049 | 0 | 9,594 |

The p95 column is the mean of the three per-run p95 values. The last column is the correctness
check: all 9 crawls reported the same number of violations, so adding workers did not lose or
duplicate any.

**Kill test.** With 4 workers, one was killed in the middle of a page. Another worker picked the
page up 37.5 s later. The crawl finished 212 pages with none failed and the same 9,594 violations.
That time depended on luck, because workers then looked for lost jobs only every 100 s; about 75 s
was seen once later. They now look about every 10 s. In two later tests, a small scan finished 50 and
51 s after a worker was killed.

**Many visitors.** With 15 simulated visitors on the demo limits, no scan was refused and everyone's
first result came within 3 s. This ran on a 4-CPU cloud machine without Docker, not on the laptop that
hosts the demo. Finishing every scan still takes as long as the pages take.

**Where it stops.** From 4 to 8 workers, the time per page rises 40% while the workers use about
4.9 of their 8 CPUs, so their own CPU is not the limit. The single sample-site server, Postgres
and the laptop's physical cores are likely causes. This has not been isolated.

**What does not scale with workers.** Fix runs go one at a time, and free model quotas limit them
more than hardware does. Grouping, computed fixes, template sampling and the cache keep the number
of calls low: 10 to 12 calls for 553 violations in the recorded runs.

**Beyond one machine.** Browser workers need only Redis and Postgres, so more hosts can join the
same queue. The fix worker and the API share a disk volume, which would have to become shared
storage. Neither has been tested across machines.

---

## 10. Deployment

One Compose file runs everything, and an override adds HTTPS, restart policies and demo limits.
The live demo runs on a spare laptop with 4 browser workers, behind Caddy and Tailscale Funnel.
See [deploy/README.md](deploy/README.md) and [deploy/LAPTOP.md](deploy/LAPTOP.md).

---

## 11. Not built yet

- Stronger isolation for builds and for Chromium than a shared kernel gives.
- Resuming a fix run from its last stage, and several fix workers at once.
- Source mapping beyond Vite and React JSX: Next.js, Vue, Svelte, server-rendered templates.
- A GitHub Action that scans a preview build and reports only new failures.
- Keyboard checks: focus order, focus traps, visible focus.
- Crawling behind a login.
- A per-site limit on parallel requests before crawling large third-party sites.
