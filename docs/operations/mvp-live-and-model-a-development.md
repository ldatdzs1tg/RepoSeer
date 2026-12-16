# MVP live smoke and Model A development

## Run the live smoke

Run from the repository root on a runner with access to PyPI and GitHub. Use a fresh, short data path for the Windows run. The smoke starts the normal Quick Analysis backend on loopback and submits the browser's HTTP request shape in current-inference mode.

```powershell
$py = '.\.venv\Scripts\python.exe'
& $py -m scripts.smoke_mvp_live --unmapped-package docopt `
    --official-outcomes 'data/d09/model-a-minimum-v1/approved-outcomes-v1.jsonl' `
    --data-dir 'data/smoke-mvp-live-next'
```

| Case | Expected result |
|---|---|
| `requests` | Package overview, verified mapping, six PyPI release features and `model_not_configured` |
| `docopt` | Package overview and `package_repository_mapping_unresolved` |
| `rocketchat-async` | `already_abandoned` with a citation from the checked outcome ledger |

`docopt` currently lists a non-GitHub homepage in its [PyPI project metadata](https://pypi.org/project/docopt/#meta). If that evidence changes, select a new package with the same mapping precondition. The report includes browser CORS preflight, provider reachability, job status and the application reason for each case. Exit status `1` indicates a failed acceptance case. The ledger and its original evidence paths must be readable by the runner.

On 2026-12-15 the workspace passed the CORS and reviewed-status cases. Both HTTPS probes encountered a connection error, and the other two analyses returned `pypi_evidence_unavailable`. The browser connected to the live API and displayed the cited known status and the PyPI retrieval error. Controlled HTTP integration tests exercise the successful six-feature and unresolved-mapping responses.

## Run the Model A development ablation

```powershell
$py = '.\.venv\Scripts\python.exe'
& $py -m scripts.evaluate_model_a_auxiliary `
    --model-a-dir 'data/d09/model-a-minimum-v1/sample-v13' `
    --auxiliary-dir 'data/d09/model-a-auxiliary-v4' `
    --output-dir 'data/d09/model-a-auxiliary-ablation-next'
```

The evaluator checks the strict sample, auxiliary sidecar and identity graph against the auxiliary build's manifest. It matches package, cutoff and repository, then uses train and validation rows from the frozen split. The validation bootstrap resamples identity groups within each label and compares fixed predictions on the same resampled groups. Its intervals describe the selected development sample.

| Inputs | ROC-AUC | Average precision | Log loss | Brier |
|---|---:|---:|---:|---:|
| CORE | 0.6545 | 0.5141 | 0.6215 | 0.2174 |
| CORE + release proxy | 0.6182 | 0.5776 | 0.6192 | 0.2151 |
| CORE + observed activity | 0.7455 | 0.6483 | 0.5372 | 0.1494 |
| CORE + activity and proxy | 0.7545 | 0.7240 | 0.5301 | 0.1488 |
| CORE + activity availability | 0.7545 | 0.6477 | 0.5047 | 0.1480 |

The 31-case validation run used 11 positives. Adding the proxy to the activity model changed log loss by −0.0071, with a paired 95% interval of approximately [−0.0256, 0.0054]. Coverage alone gave the lowest point-estimate log loss. The report is available under `data/d09/model-a-auxiliary-ablation-v2`.

## Reviewed labels and evaluation boundary

- `data/d09/model-a-minimum-v1/sample-v13` contains 86 checked rows. The test split has 10 positives and 17 negatives. The minimum requires 12 more train positives, 9 validation positives, 10 test positives and 3 test negatives.
- The added `anyplayer` test row comes from the 2024-09-30 cutoff and a verified negative follow-up through 2025-09-30. PyPI and GitHub record version 0.0.7 during the horizon. The approval and source checks are under `data/d09/cessation-llm-retry-20261215-150626-review/anyplayer-approved-v1`.
- `data/d09/model-a-auxiliary-v4` excludes all 86 connected Model A groups, including `anyplayer`. It fits 13 cutoff-specific models from a pool of 189,181 rows, each fit using only outcome windows ending before its cutoff. Use `sample-v13` with `model-a-auxiliary-v4` for subsequent development evaluation.
- `file-reader` has a complete checked cutoff and outcome release census at the 2024-06-30 cutoff. The approval records the exact PyPI upload timestamp of the release that explicitly confirmed cessation. The earlier GitHub release notice and subsequent registry archive both fall in the same outcome window. [GitHub release notice](https://github.com/mrijken/file_reader/releases/tag/v0.2.2) · [PyPI project and archive date](https://pypi.org/project/file_reader/)
- Prior negative follow-ups for `pyprotogen` and `streams-py` were rechecked against retained package and repository evidence. Both use a 2023-06-30 cutoff and end after the fixed 2024-01-01 validation boundary, so they remain outside the new Model A sample.
- `dbrownell-devtools` has checked release windows. The final version's description is a repository deprecation notice, so the package cessation date still requires authoritative evidence. [PyPI release](https://pypi.org/project/dbrownell-DevTools/0.19.10/)

Before opening a second holdout, freeze the intended live population and sampling rule, connected identity groups, label policy, maturity date for the 12-month outcome window and feature coverage required in serving. The existing retrospective test remains available for the established protocol after a candidate is frozen. The development ablation supplies no outcome metrics on it.
