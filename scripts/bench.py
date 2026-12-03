#!/usr/bin/env python3
"""Scaling benchmark for A11yPilot's browser workers. Every number is measured.

For each worker count it scales the Compose service, waits until that many workers answer,
runs a warm-up crawl (discarded), then crawls the sample site N times and records what the
API measured (from page timestamps in Postgres) plus `docker stats` samples of the workers.
With --kill it also kills one worker part-way through a crawl and measures recovery.

Usage (from the repository root, stack already built):
    CATALOG_SIZE=200 docker compose up -d --build
    python3 scripts/bench.py --workers 1,4,8 --runs 3
Writes bench/results.json and bench/RESULTS.md.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import statistics
import subprocess
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def api(base: str, path: str, body: dict | None = None) -> dict | list:
    """Calls the API. A GET is retried, so one slow poll while the machine is busy (or the API
    container restarting while workers are rescaled) doesn't throw away a long benchmark.
    Only how the script polls changes: every timing comes from Postgres, not from these calls."""
    tries = 1 if body is not None else 5
    for attempt in range(tries):
        req = urllib.request.Request(base + path, method="POST" if body is not None else "GET",
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"content-type": "application/json"})
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                data = json.load(r)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            if attempt == tries - 1:
                raise
            print(f"  (GET {path} failed: {exc}; retrying)", flush=True)
            time.sleep(2 * (attempt + 1))
            continue
        took = time.monotonic() - t0
        if took > 5:
            print(f"  (slow API call: {path} took {took:.1f} s)", flush=True)
        return data
    raise AssertionError("unreachable")


def compose(args: list[str], files: list[str]) -> str:
    cmd = ["docker", "compose"] + sum((["-f", f] for f in files), []) + args
    return subprocess.run(cmd, cwd=ROOT, check=True, capture_output=True, text=True).stdout


def scale(n: int, files: list[str], base: str) -> None:
    compose(["up", "-d", "--no-build", "--scale", f"worker={n}", "worker"], files)
    deadline = time.time() + 180
    while time.time() < deadline:
        try:
            names = [w["name"] for w in api(base, "/api/workers") if w["name"].startswith("worker@")]
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            names = []  # the API may be restarting after `compose up`
        if len(names) == n:
            return
        time.sleep(2)
    raise SystemExit(f"timed out waiting for {n} workers")


class StatsSampler(threading.Thread):
    """Samples CPU and memory of the browser worker containers every ~2 s."""

    def __init__(self):
        super().__init__(daemon=True)
        self.samples: list[dict] = []
        self.stop = threading.Event()

    def run(self):
        while not self.stop.is_set():
            out = subprocess.run(["docker", "stats", "--no-stream", "--format", "{{json .}}"],
                                 capture_output=True, text=True).stdout
            rows = [json.loads(line) for line in out.splitlines() if line.strip()]
            workers = [r for r in rows if "-worker-" in r["Name"]]
            if workers:
                cpu = sum(float(r["CPUPerc"].rstrip("%")) for r in workers)
                mem = sum(_mib(r["MemUsage"].split("/")[0]) for r in workers)
                self.samples.append({"t": time.time(), "cpu_pct_total": round(cpu, 1), "mem_mib_total": round(mem)})


def _mib(text: str) -> float:
    text = text.strip()
    for unit, f in (("GiB", 1024), ("MiB", 1), ("KiB", 1 / 1024), ("B", 1 / 1024 / 1024)):
        if text.endswith(unit):
            return float(text[: -len(unit)]) * f
    return 0.0


def crawl(base: str, url: str, max_pages: int, label: str, on_progress=None) -> dict:
    scan = api(base, "/api/scans", {"url": url, "max_pages": max_pages, "label": label})
    while True:
        d = api(base, f"/api/scans/{scan['id']}")
        if on_progress:
            on_progress(d)
        if d["status"] in ("done", "failed", "cancelled"):
            return d
        time.sleep(1)


def summarise(scan: dict) -> dict:
    m = scan["metrics"]
    return {k: m[k] for k in ("pages_done", "pages_failed", "retried_pages", "elapsed_s", "pages_per_s",
                              "avg_page_ms", "p95_page_ms", "avg_queue_wait_ms")} | {
        "scan_id": scan["id"], "violations": scan["findings"]["violations"],
        "per_worker": [w["pages"] for w in m["workers"]]}


def kill_test(base, url, max_pages, files, workers=4) -> dict:
    scale(workers, files, base)
    killed = {}

    def progress(d):
        if not killed and d["metrics"]["pages_done"] >= max(5, d["metrics"]["pages_total"] // 5):
            busy = [p for p in d["pages"] if p["status"] == "running" and p["worker"]]
            if busy:
                host = busy[0]["worker"].split("@", 1)[1]
                cid = subprocess.run(["docker", "ps", "-q", "--filter", f"id={host}"],
                                     capture_output=True, text=True).stdout.strip()
                if cid:
                    subprocess.run(["docker", "kill", cid], check=True, capture_output=True)
                    killed.update(worker=busy[0]["worker"], page=busy[0]["url"], at=time.time(),
                                  at_iso=datetime.now(timezone.utc).isoformat())

    scan = crawl(base, url, max_pages, f"kill test ({workers} workers)", progress)
    out = {"workers": workers, "killed": killed, **summarise(scan)}
    if killed:
        page = next((p for p in scan["pages"] if p["url"] == killed["page"]), None)
        if page and page["started_at"]:
            restarted = datetime.fromisoformat(page["started_at"]).timestamp()
            out["reclaimed_after_s"] = round(restarted - killed["at"], 1)
            out["reclaimed_page_status"] = page["status"]
            out["reclaimed_by"] = page["worker"]
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://localhost:8080")
    ap.add_argument("--url", default="http://sample-site:4173/")
    ap.add_argument("--workers", default="1,4,8")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--max-pages", type=int, default=250)
    ap.add_argument("--kill", action="store_true", help="also run the kill-a-worker recovery test")
    ap.add_argument("--compose-file", action="append", default=[], help="extra compose files")
    ap.add_argument("--out", default=os.path.join(ROOT, "bench"))
    args = ap.parse_args()
    files = ["docker-compose.yml"] + args.compose_file

    results = {
        "started_at": datetime.now(timezone.utc).isoformat(),
        "machine": {"cpus": os.cpu_count(), "platform": platform.platform(),
                    "docker": subprocess.run(["docker", "version", "--format", "{{.Server.Version}}"],
                                             capture_output=True, text=True).stdout.strip(),
                    "worker_limits": "1 CPU, 1 GiB, one Chromium, one page at a time"},
        "config": {"url": args.url, "max_pages": args.max_pages, "runs": args.runs},
        "series": [],
    }
    for n in [int(x) for x in args.workers.split(",")]:
        print(f"== {n} workers")
        scale(n, files, args.base)
        crawl(args.base, args.url, n * 2, f"warm-up {n} workers")  # starts every Chromium; discarded
        runs = []
        for r in range(args.runs):
            sampler = StatsSampler()
            sampler.start()
            scan = crawl(args.base, args.url, args.max_pages, f"bench {n} workers run {r + 1}")
            sampler.stop.set()
            sampler.join()
            s = summarise(scan)
            cpu = [x["cpu_pct_total"] for x in sampler.samples]
            mem = [x["mem_mib_total"] for x in sampler.samples]
            s["worker_cpu_pct_avg"] = round(statistics.mean(cpu), 1) if cpu else None
            s["worker_mem_mib_peak"] = max(mem) if mem else None
            runs.append(s)
            print(f"  run {r + 1}: {s['pages_done']} pages in {s['elapsed_s']} s = {s['pages_per_s']} pages/s")
        results["series"].append({"workers": n, "runs": runs})
        save(results, args.out)  # after every setting, so a crash later keeps what was measured
    if args.kill:
        print("== kill test")
        results["kill_test"] = kill_test(args.base, args.url, args.max_pages, files)
        print("  ", results["kill_test"])
    results["finished_at"] = datetime.now(timezone.utc).isoformat()
    save(results, args.out)
    print(report(results))


def save(results: dict, out: str) -> None:
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "results.json"), "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)
    with open(os.path.join(out, "RESULTS.md"), "w", encoding="utf-8") as f:
        f.write(report(results))


def report(res: dict) -> str:
    rows = []
    base_tp = None
    for s in res["series"]:
        tp = [r["pages_per_s"] for r in s["runs"] if r["pages_per_s"]]
        el = [r["elapsed_s"] for r in s["runs"] if r["elapsed_s"]]
        mean_tp = statistics.mean(tp)
        base_tp = base_tp or (mean_tp if s["workers"] == 1 else None)
        sd = statistics.stdev(tp) if len(tp) > 1 else 0
        speed = f"{mean_tp / base_tp:.2f}x" if base_tp else "–"
        eff = f"{mean_tp / base_tp / s['workers'] * 100:.0f}%" if base_tp else "–"
        lat = statistics.mean(r["avg_page_ms"] for r in s["runs"])
        wait = statistics.mean(r["avg_queue_wait_ms"] for r in s["runs"])
        cpu = [r["worker_cpu_pct_avg"] for r in s["runs"] if r.get("worker_cpu_pct_avg") is not None]
        pages = s["runs"][0]["pages_done"]
        retried = sum(r["retried_pages"] for r in s["runs"])
        failed = sum(r["pages_failed"] for r in s["runs"])
        rows.append(f"| {s['workers']} | {pages} | {statistics.mean(el):.1f} | {mean_tp:.2f} ± {sd:.2f} | {speed} | {eff} "
                    f"| {lat:.0f} | {wait:.0f} | {statistics.mean(cpu):.0f}% | {retried} / {failed} |")
    m = res["machine"]
    out = [
        "# Worker scaling benchmark",
        "",
        f"Measured {res['started_at'][:16].replace('T', ' ')} UTC on {m['cpus']} vCPUs ({m['platform']}), "
        f"Docker {m['docker']}. Each browser worker: {m['worker_limits']}. Target: the bundled sample site, "
        f"crawl capped at {res['config']['max_pages']} pages, {res['config']['runs']} runs per setting after a "
        "discarded warm-up. Timings come from page timestamps recorded in Postgres; CPU from `docker stats`.",
        "",
        "| Workers | Pages | Elapsed (s, mean) | Pages/s (mean ± sd) | Speed-up | Efficiency | Avg page (ms) "
        "| Avg queue wait (ms) | Worker CPU (sum) | Retried / failed |",
        "|---|---|---|---|---|---|---|---|---|---|",
        *rows,
        "",
        "Speed-up is throughput relative to 1 worker; efficiency is speed-up divided by worker count. "
        "Worker CPU is the summed CPU of all worker containers (100% = one core).",
    ]
    k = res.get("kill_test")
    if k:
        out += ["", "## Worker failure", "",
                f"With {k['workers']} workers, `{k['killed'].get('worker', '?')}` was killed with `docker kill` while scanning "
                f"`{k['killed'].get('page', '?')}`. The page was picked up again after "
                f"{k.get('reclaimed_after_s', '?')} s by `{k.get('reclaimed_by', '?')}` and ended `{k.get('reclaimed_page_status', '?')}`. "
                f"The crawl finished {k['pages_done']} pages with {k['pages_failed']} failed and {k['retried_pages']} retried "
                f"in {k['elapsed_s']} s."]
    return "\n".join(out) + "\n"


if __name__ == "__main__":
    main()
