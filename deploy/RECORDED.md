# Recorded run on GitHub Pages

[docs/index.html](../docs/index.html) is a read-only copy of a real run (run 4, December 23, 2026).
It needs no server, so it still works when the live demo is offline.

## Turn it on

GitHub's free plan serves Pages from public repositories only, so make the repository public first.

1. Open the repository's **Settings**, then **Pages**.
2. Under **Build and deployment**, set **Source** to **Deploy from a branch**.
3. Choose **main** and the **/docs** folder, then press **Save**.
4. Wait up to 10 minutes and reload the page. It shows the address, which should be
   <https://zalverine.github.io/Zyrelyx/>. If it differs, correct the link in the README.

To turn it off, set the branch to **None** on the same page.

Everything in `docs/` becomes public on that address, including the pictures in `docs/ui`.

## Where the data comes from

- [run4.json](../bench/model-runs/run4.json): the fix run, as the API returned it.
- [run4-scan.json](../bench/model-runs/run4-scan.json): the totals of the 60-page scan before it. The
  list of findings and pages was not saved, so the copy does not show one.
- `docs/recorded/run4-*.patch`: the patches in run4.json, joined into one file each. Both apply to
  `sample-site/` with `git apply`, and the shop builds with either one.

## Rebuild it

The copy uses the dashboard's own components, so rebuild it after changing them:

```
cd frontend
npm ci
npm run build:recorded
```

`backend/tests/test_recorded.py` checks that it works without a server, shows the saved numbers and
passes our own scanner.
