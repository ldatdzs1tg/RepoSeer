# D09 team collection

Ten computers can process different whole batches of the same frozen D09 cohort.
Each member keeps a local working folder and publishes checksum-checked ZIP
checkpoints to a mounted shared Google Drive folder. This workflow is separate
from the D1/D2/C1–C7 crawler assignments. Collection does not assign outcome labels.

## Captain: initialize the shared plan

All ten members need access to the existing `RepoSeer-Data` folder. Their mounted
paths may differ. Use a new D09-specific subfolder, separate from screening data.

```powershell
$repo = 'D:\coding\HUST\DataScience\RepoSeer'
Set-Location $repo
$shared = 'G:\.shortcut-targets-by-id\1fkcK7UsBtiq7-7_4_aH3FihdjYfIku0f\RepoSeer-Data\d09-team\model-a-team-v1'
& "$repo\.venv\Scripts\python.exe" -m scripts.d09_team init `
  --source-run "$repo\data\d09\drive-full-v1" `
  --inventory-dir "$repo\data\d09\archive-inventory-2019-2025" `
  --shared-dir $shared --members 10 --stop-after-batches 100
```

Initialization preserves completed and available in-progress checkpoints, shares
verified archive excerpts, freezes the roster/batch order/inventory, and divides
unfinished work among members 1–10. The scope is the first 100 batches total,
including completed work. Rerun with identical settings to publish later saved
checkpoints without changing assignments. A different scope needs a new plan;
combined results can seed it. Packages grouped in one batch stay together.

## Collect batches beyond the original 100

The frozen cohort has 218 batches. An additional plan can cover only batches
101–218, allowing the first plan's existing assignments to continue independently.
Create that range in a new shared folder; the two plans use different local work
folders and retain the original global batch IDs.

```powershell
$extra = 'G:\.shortcut-targets-by-id\1fkcK7UsBtiq7-7_4_aH3FihdjYfIku0f\RepoSeer-Data\d09-team\model-a-extra-101-218-v1'
& "$repo\.venv\Scripts\python.exe" -m scripts.d09_team init `
  --source-run "$repo\data\d09\drive-full-v1" `
  --inventory-dir "$repo\data\d09\archive-inventory-2019-2025" `
  --shared-dir $extra --members 10 --start-batch 101 --stop-after-batches 218 `
  --reuse-team $shared

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$extra\Start-Member.ps1" -Member 1 -ArchiveWorkers 16
```

`--start-batch` and `--stop-after-batches` are inclusive global batch numbers.
The example assigns 118 additional batches across ten members. It does not
reassign batches 1–100. The launcher chooses a default working folder based on
the frozen assignment, which stays stable across client updates. For a custom
`-WorkDir`, choose a new folder for the additional plan. Keep using the original
plan's launcher for its remaining work; use the extra plan's launcher for new
work. The batch range is frozen at initialization and cannot be changed by
passing a different limit to `Start-Member.ps1`.

`--reuse-team` copies checksum-verified archive cache ZIPs from a plan with the
same frozen inputs, avoiding extraction and repackaging of existing proof files.
Batch checkpoints and assignments remain specific to each plan.

The shared folder contains `team-plan.json`, `assignments.csv`, `README.md`,
`Start-Member.ps1`, a frozen client ZIP, and data bundles with READY/checksum
markers. The client includes project Python code, dependency metadata and the
README. It excludes `.env`, credentials, virtual environments and Git history,
so participants can use it without waiting for a Git push.

## Switch the existing collector to member 1

Stop the original collector with Ctrl+C and let it exit before the team starts.
Reuse its working folder to preserve partial downloads. Member 1 receives the
first unfinished batch at initialization.

```powershell
& "$repo\.venv\Scripts\python.exe" -m scripts.d09_team run `
  --shared-dir $shared --member 1 `
  --work-dir "$repo\data\d09\drive-full-v1" `
  --archive-workers 8 --max-downloads 200
```

One collector writes each local working folder. The old serial collector must
stop because its remaining work would overlap the distributed assignments.

## Other members

Each person needs Python 3.12+, `uv`, Google Drive for desktop, and access to the
shared checkpoint folders. Give each person a different member number. After
Drive finishes downloading the setup, run:

```powershell
$shared = 'G:\My Drive\RepoSeer-Data\d09-team\model-a-team-v1'
& "$shared\Start-Member.ps1" -Member 2
```

Replace the shared path and number for that person. The script verifies the
client ZIP and starts a private environment and local work folder under the
user's profile. It defaults to four archive workers. The Python command accepts
1–16 workers and a custom `--work-dir`. Ten people share connection/provider
capacity, so speedup depends on their networks and quotas.

## Keep the local collection off the system drive

Pass a work folder on a drive with sufficient free space. The launcher keeps
temporary ZIP files under that work folder and, unless `UV_CACHE_DIR` is already
set, also keeps the dependency cache there. `REPOSEER_D09_HOME` can set the base
folder used when `-WorkDir` is omitted; the default is `~/RepoSeer-D09`.

For example, after migrating the saved work to E:, resume it with:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$extra\Start-Member.ps1" -Member 1 -WorkDir 'E:\RepoSeer-D09\dcfa0b61a3e7\member-01' -ArchiveWorkers 16
```

Stop the collector before relocating its local work. Copy and verify all files,
including partial downloads, before removing the old copy. Rebuild the client
environment at its new path if it refers to the previous location.

Google Drive for desktop has a separate local cache, even for another person's
shared folder. Changing `-WorkDir` does not relocate that cache. Use Drive's
advanced settings to change its local cache directory; never clear unsynced
cache data. Cloud quota follows file ownership: uploading into a friend's
ordinary shared folder does not transfer ownership to that friend.

## Add packages after every frozen batch is assigned

Once both ranges of the original cohort are assigned, the next worker needs a
new cohort. Finishing member 1 does not release the other members' assignments.
`scripts.expand_d09_cohort` takes a separate historical hash draw, requires an
archived explicit GitHub source URL hint, and checks current PyPI source URLs.
It excludes every supplied run's package names and known repository names,
case-insensitively for repositories, and selects one package per new known
repository. The normal verifier still establishes historical associations.

Include **every existing cohort** in `--exclude-run`, including earlier solo
expansions. Use a new source folder and shared plan for each expansion:

```powershell
$newSource = 'E:\RepoSeer-D09\outside-team-v2-source'
$newShared = 'G:\.shortcut-targets-by-id\1fkcK7UsBtiq7-7_4_aH3FihdjYfIku0f\RepoSeer-Data\d09-team\model-a-outside-team-v1'
$oldRun = 'E:\RepoSeer-D09\dcfa0b61a3e7\member-01'
& "$repo\.venv\Scripts\python.exe" -m scripts.expand_d09_cohort `
  --exclude-run $oldRun --output-dir $newSource `
  --inventory-dir "$oldRun\team-inventory" --max-packages 2500 --workers 12

& "$repo\.venv\Scripts\python.exe" -m scripts.d09_team init `
  --source-run $newSource --inventory-dir "$oldRun\team-inventory" `
  --shared-dir $newShared --members 1 --stop-after-batches 10

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$newShared\Start-Member.ps1" -Member 1 -WorkDir 'E:\RepoSeer-D09\outside-team-v1\member-01' -ArchiveWorkers 16
```

The source directory contains checked query receipts, resumable screening
observations, and `expansion-ready.json` with the overlap audit. The published
plan uses its own batch IDs, checkpoints, and working folder. This is a
retrospective cohort selected using historical and current source-link hints;
it does not assign outcome labels or establish prospective accuracy.

## Finish the existing plans on one computer

The captain can process unfinished assignments from all three existing plans,
including member numbers originally allocated to other teammates:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File 'E:\RepoSeer-Finish-Existing.ps1'
```

This runs `scripts.finish_d09_existing` with 16 archive workers, one member at a
time. It checks ready shared checkpoints before starting each member, skips
finished work, and publishes results into the original shared plans. Local work
uses `E:\RepoSeer-D09\finish-existing`; matching saved member directories on E:
are reused when available. No new cohort or assignment plan is created.

Rerun the same command after interruption or shutdown. Add `-PlanOnly` to preview
the queue without starting collection. The current report is
`E:\RepoSeer-D09\finish-existing\progress.json`; previews use `preview.json`.
Fresh active owners are allowed to finish their work, and the coordinator
checks again after 60 seconds if all remaining assignments are already running.
The existing per-directory locks and frozen-client checks stay in force.

## Shared checkpoints and handoff

Workers attempt to publish new archive proofs, available batch checkpoints and
heartbeats every 120 seconds, after each pass and on a normal Ctrl+C exit.
Large checkpoints can take longer to package and sync. Unchanged batch
checkpoints reuse their published bundles. A moving input is
deferred instead of publishing inconsistent data. Local work survives sync errors.
Peers import verified proof packs between passes. Different batches can still
need the same archive before another member's proof pack arrives.

Drive sync is eventually consistent. Local publication is not a cloud upload
receipt. Wait for sync to finish on both computers before handing off. Missing,
partial or checksum-mismatched bundles are treated as not yet synced. Use only
one active computer per member number. A recent heartbeat checks for accidental
reuse; it is not a distributed filesystem lock. Its stale-owner check expires
after ten minutes following an abrupt failure.

Completed archive proofs are shared automatically. Unfinished `.part` files stay
local to avoid repeatedly uploading large changing files. To transfer those
bytes too, stop the member and publish a final checkpoint:

```powershell
& "$repo\.venv\Scripts\python.exe" -m scripts.d09_team sync `
  --shared-dir $shared --member 1 `
  --work-dir "$repo\data\d09\drive-full-v1" --include-partials
```

Another computer can then resume that member number in a new local working
folder. The client restores saved batch checkpoints and any published partial
bytes. It keeps existing local batch work in preference to a shared restore.

For a background member, request a graceful stop at its next bounded pass:

```powershell
& "$repo\.venv\Scripts\python.exe" -m scripts.d09_team stop `
  --work-dir "$repo\data\d09\drive-full-v1"
```

It publishes the saved checkpoint before exiting. Restarting the member clears
the old stop request and resumes the assignment.

## View progress and assemble data for review

To process every published team plan with one command on the captain's current
computer, use the E: launcher:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File 'E:\RepoSeer-Review-All.ps1'
```

It captures all ready plan and batch bundle identities before reading data,
restores completed and unfinished checkpoints into separate plan folders, and
audits completed batches. Publisher discovery runs once per distinct historical
registry, targeting the union of packages actually gathered by those plans.
Query checkpoints are shared between review snapshots with identical search
inputs, so resuming does not repeat successful network requests.

Outputs stay under `E:\RepoSeer-D09\all-members-review`. `REPORT.md` summarizes
every plan, missing checkpoints and audit errors. Combined JSONL files retain
the origin of each candidate or notice; duplicate package-cutoffs and identical
notices are represented once. `combined-model-registry.json` is a checked union
for later sample assembly. Conflicting package histories stop that union instead
of silently choosing one registry. No labels or model fitting are performed.

Each normal launcher invocation captures newly synced data. Use `-Resume` to
continue the previous review without changing its pinned source inputs, or use
`-OutputDir '<saved folder>'` to resume a particular snapshot.
`-SkipPublisherDiscovery` produces an offline
review without live publisher queries. The snapshot does not alter live
collector directories or shared assignments. Work that has not yet synced from
another member remains listed as unavailable.

Batch results include their retained source evidence. The broader shared
download cache is indexed in `archive-cache-index.json` without duplicating it
into every review. Add `-IncludeArchiveCache` if a full local copy of those
additional cache packs is needed.

The underlying command for another computer or shared mount is:

```powershell
& "$repo\.venv\Scripts\python.exe" -m scripts.review_d09_team --team-root '<shared d09-team folder>' --output-dir '<new local review folder>' --publisher-cache-dir '<local publisher query cache>'
```

```powershell
& "$repo\.venv\Scripts\python.exe" -m scripts.d09_team status --shared-dir $shared

$combined = "$repo\data\d09\team-combined-$(Get-Date -Format 'yyyyMMdd-HHmmss')"
& "$repo\.venv\Scripts\python.exe" -m scripts.d09_team assemble `
  --shared-dir $shared --output-dir $combined

& "$repo\.venv\Scripts\python.exe" -m scripts.audit_d09_readiness `
  --run-dir $combined --inventory-dir "$combined\team-inventory" `
  --output-dir "$combined-review"
```

Status reports combined completed/remaining batches, mapping counts, shared
proofs and member heartbeats as synced to that computer. Assembly restores the
latest completed checkpoints into a new directory, even before everyone finishes.
Use another new directory for a later snapshot. Original batch IDs and the
`prepare_d09_model_a --run-dir` layout are preserved. Outcome approvals still
enter preparation through `--outcomes --approved-only`.

## Update the frozen client

When collector fixes are needed, stop active team members first. The captain can
publish the updated local code without copying existing dataset bundles again:

```powershell
& "$repo\.venv\Scripts\python.exe" -m scripts.d09_team update-client --shared-dir $shared
```

The update records its previous verified plan and permits reuse only when the
entire frozen cohort and assignments match. Launchers use a separate client
directory per runtime version, so the next start picks up the published code.
