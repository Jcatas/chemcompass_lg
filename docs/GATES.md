# Stage pass conditions and the single-controller policy

Use the LG worker to launch stage compute. Keep the Observer in read-only mode and disable
the legacy Web worker for LG-backed deployments.

## 1. Where the conditions live

`code/shared/pipeline_observer.py` — the `STAGES` table (line 675ff). Every entry carries
`check` (+ optional `prereq` and `progress`). `progress` is display only; the gate is `check`.
All nine `check` functions delegate to the release validators — none of them re-implements a
threshold.

| Stage | Observer node | Check function | Validator it calls | Inputs |
|---|---|---|---|---|
| smiles | `stage1-smiles` | `_stage1_ok` | `validate_stage1_output` | `01_smiles/all_smiles.csv`, expected sources from `CHEMCOMPASS_STAGE1_MANIFEST` |
| cas | `stage2-cas` | `_stage2_count_ok` | `validate_stage2_output` | `01_smiles/all_smiles.csv`, `02_cas/` |
| suppliers | `stage2b-suppliers` | `_stage2b_ok` | `validate_stage2b_outputs` | `02_cas/suppliers/` (ASKCOS + LookChem + ChemicalBook) |
| askcos | `stage3-askcos` | `_stage3_ok` | `validate_stage3_output` | `02_cas/no_cas.txt` **must exist**, `03_askcos_raw/` |
| routes | `stage4-routes` | `_stage4_ok` | `validate_stage4_output` | `03_askcos_raw/askcos_results`, `04_routes/` |
| conditions | `stage5-conditions` | `_stage5_ok` | `validate_stage5_output` | `04_routes/`, `05_routes_with_conditions/` |
| format | `stage6-format` | `_stage6_ok` | `validate_stage6_output` | `05_routes_with_conditions/flat`, `06_for_chemrstrategist/` |
| paroutes | `stage7-paroutes` | `_stage7_ok` | `validate_stage7_output(..., strict_enrichment=True)` | `05…/flat`, `01_smiles/all_smiles.csv`, `CHEMCOMPASS_PAROUTES_TEMPLATES`, `07_paroutes_all_steps/` |
| selector | `stage8-selector` | `_stage8_ok` | `validate_stage8_output` | `07_paroutes_all_steps/`, `08_route_selector_pro/` |

Stage 8 additionally declares `prereq = _stage8_prereq_ok` → `_stage7_ok()`; a Stage 8 that
runs without a complete Stage 7 is refused even if `08_*` files look plausible.

### Vacuous batch

`pipeline_contract.is_vacuous_stage` (line 85): stages `askcos, routes, conditions, format,
paroutes, selector` are complete when Stage 2 is strictly complete **and** `no_cas.txt` is
empty because no molecules belong to the no-CAS partition. A missing or unverified
`no_cas.txt` does not satisfy this gate.

## 2. Two authorities, one implementation

The agent layer asks both:

```
validator  = orchestrator `_safe_stage_check(stage)`      (probe_validate.py)
observer   = pipeline_observer.STAGES[...]["check"]()     (probe_observer_gate.py)
advance    = validator AND observer
```

They are two entry points into the same validators, so a disagreement means the artifacts or
the configuration are inconsistent (half-written directory, two schedulers, stale cache).
Handling:

- both `true` → `succeeded`, `validation.validator = "validator+observer"`;
- both `false` → `failed`/`blocked` with the validator's reason;
- **disagree** → `failed`, `error_code = gate_disagreement:<stage>`, category
  `validation_failed` — terminal, never retried, never relaxed.

## 3. Single controller

- The LG worker claims a single stage through `JobService.run_stage`. A second LG worker
  claiming the same execution key receives `in_flight`.
- LG blocks stage launch when it detects `pipeline_observer.py --auto` or another
  legacy Web execution controller. Read-only Observer commands include `--watch` and `--json`.
- A reported controller probe error blocks the launch. Resolve the probe error or stop the
  competing controller before retrying.
- Use the [Web cutover instructions](WEB_INTEGRATION_M0_CONTRACT_2026-12-07.md#5-single-controller-deployment)
  to disable legacy execution and configure its lease during a handover.

## 4. Recovering a blocked stage

- **CAS.** Inspect `cas_retry_plan.json` after a transient lookup failure. If it requests
  `retry_failed_only` and matches the current input, rerun with the existing CAS workspace
  so that the core can reuse the classified molecules.
- **Suppliers.** If a fallback scan is still running, wait for it to finish, then rerun with
  that scan's workspace to collect its results. The core checks for a live scan of the same
  source before starting one.
- **Stage 8.** Check `auth_error` in `08_route_selector_pro/retry_plan.json`. The core stops
  on the first HTTP 401 or 403. Check the operator's model profile and credentials before
  resuming.
