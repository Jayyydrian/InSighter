# Offline face-evaluation runbook

Use only a consented, partner-approved data set after the separate consent and
DPO review. The evaluator is for aggregate metrics; it must not be used to
publish images, embeddings, templates, file names, or participant identifiers.
The supplied group-map labels must not be names or participant codes. The
evaluator replaces them with `group_1`, `group_2`, and so on, and suppresses
groups smaller than five participants. `--min-group-size` may raise, but not
lower, that minimum.

The evaluator's socket guard is Python-level only. Native code or another
process can bypass it. For an additional Windows boundary, run the following
from an elevated PowerShell session, changing the venv path to the dedicated
face environment:

```powershell
$FacePython = (Resolve-Path 'C:\Users\<user>\face_app_env\Scripts\python.exe').Path
New-NetFirewallRule `
    -DisplayName 'InSighter face evaluation outbound block' `
    -Direction Outbound `
    -Program $FacePython `
    -Action Block `
    -Profile Any
```

Remove only that named rule after evaluation, if appropriate:

```powershell
Get-NetFirewallRule -DisplayName 'InSighter face evaluation outbound block' |
    Remove-NetFirewallRule
```

Keep the data directory, session manifest, group map, and output directory
outside the repository. The model directory must also be outside the
repository. The output must be outside both the repository and data directory.
An existing output file is preserved unless `--overwrite` is explicitly given.
Failure reports never replace an existing file.
Failures report category codes only, such as `too_few_people`,
`model_load_failed`, or `file_or_runtime_io`; exception messages and paths are
not emitted. `no_face_detected` counts remain separated by model.

Set the model-root variable only in the evaluation process environment:

```powershell
$env:INSIGHTER_FACE_MODEL_ROOT = 'C:\path\to\approved\models'
$FacePython = 'C:\Users\<user>\face_app_env\Scripts\python.exe'
```

Validate the directory layout without loading models:

```powershell
& $FacePython scripts\face_eval.py `
    --data C:\face_eval_data `
    --check-layout
```

Check participant, photo, session, header, seed, and optional group-map
requirements without loading a model:

```powershell
& $FacePython scripts\face_eval.py `
    --data C:\face_eval_data `
    --sessions C:\face_eval_sessions.json `
    --groups C:\face_eval_groups.json `
    --seed 20261201 `
    --check-plan
```

Validate the seeded split before inference. The session side file must map every
participant and image filename to a capture-session label; it must be stored
outside the data directory:

```powershell
& $FacePython scripts\face_eval.py `
    --data C:\face_eval_data `
    --sessions C:\face_eval_sessions.json `
    --seed 20261201 `
    --validate-split `
    --out C:\face_eval_output\split-check.json
```

The default split is a seeded 80/20 identity-disjoint calibration/held-out
cohort. With at least 20 participants, `--identity-disjoint-calibration`
selects a seeded 50/50 identity-disjoint calibration/held-out cohort. Exact
cross-participant duplicate image bytes are excluded from all sets and counted
as `cross_participant_duplicate`. Perceptual near-duplicates are grouped by
16x16 DCT pHash with Hamming distance at most 12; linked capture sessions stay
in one template/probe partition. This is a conservative generated-data setting,
not a validated detector of identity or duplicate photographs in a real pilot.

Run the full evaluation with a new output path:

```powershell
& $FacePython scripts\face_eval.py `
    --data C:\face_eval_data `
    --sessions C:\face_eval_sessions.json `
    --groups C:\face_eval_groups.json `
    --seed 20261201 `
    --out C:\face_eval_output\results.json
```

To raise the group suppression floor, add `--min-group-size 8` (or another
integer of at least five). To request the optional synthetic-noise timing block,
add `--include-synthetic-timing`; it is off by default and is not a substitute
for route timing or face-recognition evaluation. Use `--overwrite` only when
replacing a previously reviewed result is intended.

## Pair-count planning guide

The table gives the smallest total participant count `N` that meets each
pair-count condition in the evaluator. `q` is the number of probe images per
person after the session split. The generated manifests use 4/2 photos for
6 photos over two sessions, 4/4 for 8 over two sessions, and 5/5 for 10 over
two sessions. For three sessions they use 2/2/2, 3/3/2, and 4/3/3,
respectively. The evaluator selects the smallest session component as probe;
the seed deterministically breaks ties. Always verify the actual manifest and
seed using `--check-plan` and `--validate-split`.

| Photos/person | Sessions | `q` | Mode | `N` for 1e-3 calibration resolution | `N` for 30 held-out genuine pairs | `N` for 3/n <= 1e-3 |
|---:|---:|---:|:---:|---:|---:|---:|
| 6 | 2 | 2 | 80/20 | 29 | 71 | 196 |
| 6 | 2 | 2 | 50/50 | 46 | 29 | 79 |
| 6 | 3 | 2 | 80/20 | 29 | 71 | 196 |
| 6 | 3 | 2 | 50/50 | 46 | 29 | 79 |
| 8 | 2 | 4 | 80/20 | 22 | 36 | 136 |
| 8 | 2 | 4 | 50/50 | 34 | 20 | 55 |
| 8 | 3 | 2 | 80/20 | 29 | 71 | 196 |
| 8 | 3 | 2 | 50/50 | 46 | 29 | 79 |
| 10 | 2 | 5 | 80/20 | 19 | 26 | 121 |
| 10 | 2 | 5 | 50/50 | 30 | 20 | 49 |
| 10 | 3 | 3 | 80/20 | 24 | 46 | 161 |
| 10 | 3 | 3 | 50/50 | 38 | 20 | 65 |

These are arithmetic minima, not recommended pilot sizes. They use
`k = floor(0.8N)` and `h = N-k` for 80/20, or `k = floor(N/2)` and `h=N-k`
for 50/50. Calibration impostor scores are `q*k*(k-1)`; held-out genuine
scores are `q*h`; held-out impostor scores are `q*h*(h-1)`. A threshold is
resolvable at 1e-3 when there are at least 1,000 calibration impostor scores;
the evaluator reports EER only with at least 30 genuine scores. The last
column uses 3/n with at least 3,000 held-out impostor pair scores. Odd
participant counts in 50/50 mode use the evaluator's floor split and are
therefore off by one participant.

## Interpretation limits and collection requirements

The rows assume every image is usable, no participant is removed for
duplicates or invalid layout, and each participant contributes exactly `q`
probe images. They describe the evaluator's pair arithmetic only. Scores share
participants, templates, images, and sessions, so pairs are not independent
trials; `3/n` from pair counts is not a defensible population FAR claim.
Synthetic-data results validate the protocol and CLI only, not recognition
accuracy, liveness, demographic performance, or a production threshold.

A defensible pilot needs prior written partner approval and DPO review,
documented consent and withdrawal procedures, a prespecified model/threshold
protocol, and a held-out identity cohort that is never used for tuning. Collect
only the approved minimum number of participants and frames, with captures
across independently recorded sessions and realistic approved variation in
camera, distance, lighting, pose, and ordinary appearance. Record anonymous
session labels at capture time; do not infer them later. Any approved group
analysis must have at least five evaluated participants per emitted group,
but that privacy floor is not a statistical power guarantee. Plan uncertainty
at the participant/session level rather than treating image-pair counts as
independent. Do not recruit or collect until the written answers and DPO
review are complete.
