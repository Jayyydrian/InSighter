# Face Pilot Runbook Draft

This is a draft for an approved capstone pilot only, not authorization to collect data or enable face login. Do not use real participant data until consent and partner DPO review are complete. Keep face login off and the recognition threshold unchanged outside an explicitly approved disposable test.

## Locked run folder and environment

Use the face-evaluation environment and a locked folder below the operator's profile. Never use a drive root for input or output. The example creates folders but does not change the live shell's `USERPROFILE`; pass the disposable profile to the wrapper. Do not clear inherited environment variables that the evaluator needs. The wrapper clears child `INSIGHTER_*` variables, so pass every required one explicitly with `-ExtraEnv`.

```powershell
$facePython = 'C:\Users\63961\face_poc_env\Scripts\python.exe'
$runId = Get-Date -Format 'yyyyMMdd-HHmmss'
$runRoot = Join-Path $env:USERPROFILE ".insighter\pilot_runs\$runId"
$profile = Join-Path $runRoot 'profile'
$out = Join-Path $runRoot 'output'
New-Item -ItemType Directory -Force -Path $profile, $out | Out-Null
icacls $runRoot /inheritance:r /grant:r "$($env:USERNAME):(OI)(CI)F" /T /C
```

Confirm the ACL, available space, approved storage location, and the model folder before proceeding. Set the model-root value to the approved model folder without printing it:

```powershell
$modelRoot = 'C:\path\to\approved-model-folder'
if (-not $modelRoot -or -not (Test-Path -LiteralPath $modelRoot -PathType Container)) {
    throw 'The approved face model folder is unavailable.'
}
```

Do not paste participant images or identifiers into chat. Do not point the evaluator at the repository, a production database, or an unapproved photo folder.

## Pilot layout check

The approved pilot data folder is `C:\face_eval_data`. The layout check only checks the dataset layout; it does not authenticate anyone. Each participant folder must contain the consented images required by the evaluator. Keep the output separate from both the input folder and repository.

Run these commands from a project checkout that contains `scripts/face_eval.py`; this documentation-only branch does not include the evaluator script.

```powershell
$data = 'C:\face_eval_data'
$layoutCommand = "& '$facePython' scripts\face_eval.py --data '$data' --out '$out\pilot-layout.json' --check-layout"
& 'C:\insighter_runlog\run.ps1' -Command $layoutCommand `
    -DatabasePath (Join-Path $runRoot 'throwaway.sqlite3') `
    -Port 5067 -UserProfile $profile `
    -ExtraEnv @{ INSIGHTER_FACE_MODEL_ROOT = $modelRoot }
```

Do not run against `C:\face_eval_data` unless its dataset and use have received partner approval. Stop and report a missing dependency or failed layout check; do not install dependencies or bypass a failure.

## Full evaluation

Run only after the layout check passes and the partner has approved the exact image set, procedure, retention, and output location. Use a fresh run folder for each attempt.

```powershell
$fullCommand = "& '$facePython' scripts\face_eval.py --data '$data' --out '$out\pilot-metrics.json'"
& 'C:\insighter_runlog\run.ps1' -Command $fullCommand `
    -DatabasePath (Join-Path $runRoot 'throwaway.sqlite3') `
    -Port 5067 -UserProfile $profile `
    -ExtraEnv @{ INSIGHTER_FACE_MODEL_ROOT = $modelRoot }
```

The evaluator runs offline and reports aggregate metrics; it does not log in to the desktop application or enroll a production user. Keep all generated reports in the locked `$out` folder. Do not send raw images, templates, secrets, or participant labels back for review.

## What to paste back

Paste only the command's final success/failure line, sanitized aggregate run summary, elapsed time, aggregate metrics that contain no person/file/account/device identifiers, dependency versions, and any sanitized exception class/message. Confirm that the output stayed in the locked folder and whether approved cleanup completed.

Never paste images, the full report if it contains labels, database contents, credentials/secrets, full environment output, or identifiable file names. If uncertain whether a field identifies someone, omit it and ask the DPO.

## Manual camera check

The manual application camera test is blocked until Phase 4 provides the face packages in the app environment and the partner approves the procedure. Do not run it now. Its separate prerequisites and result table are in [manual-camera-test-script.md](./manual-camera-test-script.md).

## Generated-image command dry-run

Before any pilot, validate the commands using generated images in a disposable folder, not `C:\face_eval_data`. Create a test layout with the evaluator's minimum number of synthetic image files per test identity, lock the output folder, and run the same layout/full command forms through the wrapper using that disposable data path. Do not use participant files, the real profile database, or production models for this dry-run. A missing model or no-face result is a validation failure to report, not a reason to change thresholds or install packages.

Dry-run evidence collected for this draft: the face venv generated two folders with six synthetic 64x64 PNGs each. Through the wrapper, the layout command returned `{"layout_errors":0,"people":2,"photos_per_person":{"max":6,"median":6.0,"min":6}}`. The full command was also invoked with a disposable empty model directory and returned the sanitized `{"errors":{"evaluation_error":1}}` with exit code 2. The approved model-root variable was unset and no model weights were available, so this does not validate recognizer output or metrics. No packages were installed and no real photo folder was accessed.
