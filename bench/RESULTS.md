# Worker scaling benchmark

Measured 2026-12-03 12:59 UTC on 16 vCPUs (Windows-11-10.0.26300-SP0), Docker 29.10.1. Each browser worker: 1 CPU, 1 GiB, one Chromium, one page at a time. Target: the bundled sample site, crawl capped at 250 pages, 3 runs per setting after a discarded warm-up. Timings come from page timestamps recorded in Postgres; CPU from `docker stats`.

| Workers | Pages | Elapsed (s, mean) | Pages/s (mean ± sd) | Speed-up | Efficiency | Avg page (ms) | Avg queue wait (ms) | Worker CPU (sum) | Retried / failed |
|---|---|---|---|---|---|---|---|---|---|
| 1 | 212 | 328.3 | 0.65 ± 0.04 | 1.00x | 100% | 1521 | 157635 | 47% | 0 / 0 |
| 4 | 212 | 95.9 | 2.21 ± 0.02 | 3.42x | 85% | 1743 | 40220 | 203% | 0 / 0 |
| 8 | 212 | 71.4 | 2.97 ± 0.09 | 4.59x | 57% | 2450 | 27094 | 488% | 0 / 0 |

Speed-up is throughput relative to 1 worker; efficiency is speed-up divided by worker count. Worker CPU is the summed CPU of all worker containers (100% = one core).

## Worker failure

With 4 workers, `worker@643a7cf0464f` was killed with `docker kill` while scanning `http://sample-site:4173/products`. The page was picked up again after 37.5 s by `worker@5e9b8f09ae90` and ended `done`. The crawl finished 212 pages with 0 failed and 1 retried in 151.41 s.
