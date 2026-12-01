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
average hash with Hamming distance at most four; linked capture sessions stay
in one template/probe partition.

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
