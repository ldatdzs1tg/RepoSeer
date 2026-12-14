# Connected identity groups for model evaluation

## Identity boundary

A checked PyPI package-to-GitHub-repository mapping is an undirected edge
between canonical `pypi:<name>` and `github:repository:<numeric-id>` nodes.
All nodes joined by any path form one identity group. Examples:

- One package changes repository: both repositories stay together.
- A monorepository serves several packages: those packages stay together.
- A migration connects two shared repositories: every reachable package and
  repository stays together even if no single strict labeled row contains
  the entire chain.

Build the graph from all available **verified** mappings, including unknown
outcomes and rows later removed by temporal or feature-quality gates.
Unverified URLs or draft labels never create edges. A missing repository
mapping is not a new synthetic repository.

`identity-groups.json` stores the version and sorted unique verified edges.
Each `identity_group_id` hashes the canonical sorted component membership.
The graph's SHA256 is independent of input order, duplicates and outcome
values; new links require a new frozen dataset and can change component IDs.
The prepared artifacts and source manifests retain their own checksums.

## Model A (confirmed cessation)

The existing chronological windows, horizon/label availability guards, and
shared-event purge remain unchanged. Later cohorts reserve entire connected
identities (test, validation, then train), including unlabeled later rows.
A package already linked elsewhere can reserve its identity at an unmapped
later cutoff. Minimum-sample and calibration checks count independent
components; fit weights use inverse component size. The legacy
`repo_group_disjoint` audit field remains as a compatibility alias of the
stricter `identity_group_disjoint` result.

Curated samples store the checked graph from **all** their inputs, not only
the selected strict rows. Supply the latest all-member review with
`--identity-review-dir` when assembling or auditing an older sample.
The standalone review loader verifies original mapping evidence against
its audit manifests and fails closed if a source cannot be read.

## Release inactivity (separate target)

The v2 protocol hashes the connected group and the split seed to assign
train/validation/test. Evaluation selects one latest eligible case per
group before reading the target or feature quality; there is no fallback
to an older convenient case. All prepared rows include
`identity_group_id`. Validation tuning/calibration and train fit weights
use the same component boundary. Training rejects the old v1 protocol.

Use `--prior-dataset` once for each previously fitted/evaluated dataset
when constructing a new holdout. Only checked identity columns and
historical edges are imported; previously exposed components cannot enter
the new test. No target or feature values from those old split files
determine the new assignment. Without specifying the earlier datasets,
a new split is internally disjoint but not certified untouched.

## Standalone graph audit

From RepoSeer, on a freshly chosen output directory:

```powershell
$review = (Get-Content 'E:\RepoSeer-D09\all-members-review\CURRENT.json' -Raw | ConvertFrom-Json).output_dir
& .\.venv\Scripts\python.exe -m scripts.build_identity_groups `
  --review-dir $review `
  --output-dir 'E:\RepoSeer-D09\identity-groups-v1'
```

This does not label outcomes or train a model. Do not overwrite existing
prepared datasets or reports. The previous release-inactivity v1 evaluation
has a known migrated-package overlap and is development evidence only.
The next dataset must be rebuilt and audited before new training.
