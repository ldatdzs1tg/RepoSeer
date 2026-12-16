# Automating D09 outcome labeling

The practical workflow is programmatic proposals, a small independently reviewed reference set, and ongoing audits. The team does not need to manually annotate every package-cutoff. Its reference labels establish whether the automatic rules or an evidence-reading language model are accurate enough to use at scale.

## First pass: available now

Run the offline proposer against a completed all-member review snapshot:

```powershell
$review = 'E:\RepoSeer-D09\all-members-review\20261115-165108-522'
& .\.venv\Scripts\python.exe -m scripts.propose_d09_labels `
  --review-dir $review --output-dir "$review\auto-label-drafts-v1"
```

Choose a new output folder for each run. It checks the audited mapping and retained release response hashes, uses only verified package-cutoff mappings, and preserves the original decisions.

The rules propose:

- `suggested_label: 1` for a first-party self-cessation statement observed within the outcome window, provided there is no earlier observed self-cessation or later release conflict. The statement's observation date does not establish the effective date, so the proposal still needs verification.
- `suggested_label: 0` for an exact-package release in the final 90 days of the completed horizon, when the collected notices contain no unresolved cessation statement. The release is supporting evidence, not proof of complete follow-up.
- `suggested_label: null` for ambiguous scope, unknown authority, scheduling, possible preexisting cessation, contradictions, unfinished horizons, or insufficient evidence. Silence is never automatically treated as abandonment.

Exact package names and explicit self-reference help reject dependency and feature notices. These rules are heuristics and can fail. All final `label` values remain null, and no confidence scores or formal outcome approvals are fabricated.

`draft-labels.jsonl` covers all verified cutoffs. `repository-review-queue.jsonl` reduces repeated triage to one case per repository, preferring training-period cases for rule development. `assigned-review-suggestions.jsonl` provides a comparison sidecar for the existing 100 review assignments. Multiple cutoffs from one repository are correlated and must not be counted as independent examples.

## What the initial human review is for

Review a small reference set independently before exposing annotators to suggestions. The existing case-selected 100 can reveal errors and provide examples; add randomly sampled cases before estimating population-level accuracy or coverage. Use training-period cases to revise rules. Keep separate cases for checking the revised labeler.

Measure positive precision, negative precision, abstention, and error categories separately, including by time period and source type. A small sample cannot establish a very low error rate. Establish acceptable error rates and sufficient audit evidence before allowing automatic acceptance. Continue sampling accepted labels and review disputed cases.

Review verified cessation cases to improve positive recall, alongside ordinary maintained packages and false dependency notices. Random sampling alone may find too few rare cessation events. Record this stratification rather than interpreting the selected class balance as population prevalence.

## Scaling further

An evidence-reading language model can extract the package being discussed, maintainer authority, announcement date, effective date, scheduling, migration, and exact supporting spans. A pretrained model can begin with instructions and a few reviewed examples; fine-tuning is optional. Ground the extraction in retained full source revisions, not just keyword snippets. Validate citations, timestamps, package identity, coverage, and conflicts deterministically. Missing facts require abstention.

The offline proposer still makes no paid API calls. The separate
`scripts.triage_d09_evidence` and `scripts.review_d09_evidence_llm` commands now
assemble checked evidence packets and validate supplied or explicitly requested
live structured reviews. They require exact quotations, distinguish excerpts
from full primary sources, and do not create outcome approvals. See the
[evidence-growth and auxiliary-model workflow](d09-evidence-growth-and-auxiliary.md).
Its usefulness and error rate must be checked on the independently reviewed
reference set. Agreement between two models alone does not establish correctness.

After audit, a versioned silver-label policy can admit validated automatic labels into an experimental training set. Keep gold and silver provenance separate, and compare gold-only fitting against gold-plus-silver fitting using independently verified validation and test outcomes. Current strict preparation/training requires formal `OutcomeReview` approvals; these draft files do not bypass it. Any silver training mode must be explicit and retain the same time and repository separation.

Generate labels from outcome evidence rather than the abandonment predictor's own forecasts. Features for that predictor remain limited to information available at the cutoff. Do not evaluate against automatically generated copies of its training target.

Programmatic labeling with abstention is an established weak-supervision approach; see the [Snorkel paper](https://arxiv.org/abs/1711.10160) and [labeling-function guide](https://snorkelproject.org/get-started/). No Snorkel dependency is required for this first rules pass.

## Revised cessation proposals

`scripts.propose_d09_labels_v2` removes the final-90-day requirement and uses an exact-package release anywhere in the outcome year. Repository URL changes on a release no longer erase that package's upload. The proposer also reads retained pinned documents, recognizes more wording, handles handovers and continued maintenance, and reuses source-checked approved outcomes and cessation ledgers.

Pass `--reference-prepared-dir` for a prepared reference sample and repeat `--notice-scan` for retained repository notice scans. Negative approvals apply only to their exact package-cutoff; approved cessation events can establish outcomes or known-status exclusions at other verified cutoffs. Automatic text/release proposals remain distinct from those references and do not create new strict approvals. Split tags use the actual Model A defaults, starting validation in 2022 and test in 2024.

## Separate release-inactivity target

The user also selected an automatic target for **no new PyPI package version during the following 12 months**. Its labels belong to a separate dataset:

- `1`: no new version in the mature outcome window, established from matching release censuses or agreement of the historical and publisher version sets in that window.
- `0`: at least one verified new version in the window. An upload of another artifact for an already existing version is not a new version.
- `null`: an unresolved disagreement within the window, unavailable source, input conflict, failure, or unfinished horizon. Empty/missing source data never establish inactivity.

This definition counts subsequently yanked versions if their uploaded files are retained. Window-level reconciliation can resolve mismatches in old artifacts without changing the target, but discrepancies concerning releases inside the outcome window remain unresolved. Source agreement cannot rule out omissions common to both providers.

```powershell
$review = 'E:\RepoSeer-D09\all-members-review\20261115-165108-522'
& .\.venv\Scripts\python.exe -m scripts.label_d09_release_inactivity `
  --review-dir $review --output-dir "$review\release-inactivity-v1" `
  --project-cache-dir 'E:\RepoSeer-D09\release-inactivity-cache' --workers 8

& .\.venv\Scripts\python.exe -m scripts.refine_d09_release_inactivity `
  --input-dir "$review\release-inactivity-v1" `
  --output-dir "$review\release-inactivity-v2"
```

The first command checkpoints each package and caches publisher responses on E:. Resume an interrupted first command by adding `--resume`. The refinement uses the checked cached sources without further network requests and requires a fresh output directory.

`release-inactivity-labels.jsonl` covers all verified mapping cutoffs. `recently-active-labels.jsonl` selects packages with a verified release during the previous year for studying onset of inactivity. The full dataset includes projects already quiet at cutoff; the two populations answer different questions.

Do not mix release-inactivity labels into the confirmed-cessation dataset. Select this target explicitly in a separate training path, retain the same time and repository separation, and restrict predictor features to information available at cutoff. These commands label data; they do not fit or deploy a model.
