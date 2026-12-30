# Local integration baseline

Use the baseline tool to record the LG checkout with its bundled core and the Web checkout. It
records commits, uncommitted changes, Python versions, and optional hashes of pipeline outputs.
The generated baseline stays in `baseline/integration-baseline.json` in your local checkout.

## Record and verify

```bash
python tools/baseline.py record
python tools/baseline.py verify
```

To include pipeline outputs, pass the directory containing the attempt workspaces to
`record --workspace` and set `CHEMCOMPASS_BASELINE_WORKSPACE` to the same directory when verifying.
Set `CHEMCOMPASS_LG_SRC` and `CHEMCOMPASS_WEB_ROOT` if the repositories are in other locations.

Verification reports `PASS` when a recorded commit is an ancestor of the current checkout or an
artifact matches its hash. Missing repositories and changed patches report `FAIL`. Missing optional
artifacts report `SKIP`. Verification reads existing artifacts and does not run the pipeline.
