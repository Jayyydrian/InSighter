# Face Pilot Runbook Draft

This is a draft for an approved capstone pilot only, not authorization to collect data or enable face login. Do not use real participant data until consent and partner DPO review are complete. Keep face login off and the recognition threshold unchanged outside an explicitly approved disposable test.

## Locked run folder and environment

Use the face-evaluation environment and a locked folder below the operator's profile. Never use a drive root for input or output. The example creates folders but does not change the live shell's `USERPROFILE`; pass the disposable profile to the wrapper. Do not clear inherited environment variables that the evaluator needs. The wrapper clears child `INSIGHTER_*` variables, so pass every required one explicitly with `-ExtraEnv`.

```powershell
$facePython = 'C:\Users\63961\face_integration_env_v2\Scripts\python.exe'
$runId = Get-Date -Format 'yyyyMMdd-HHmmss'
$runRoot = Join-Path $env:USERPROFILE ".insighter\pilot_runs\$runId"
$profile = Join-Path $runRoot 'profile'
$out = Join-Path $runRoot 'output'
New-Item -ItemType Directory -Force -Path $profile, $out | Out-Null
icacls $runRoot /inheritance:r /grant:r "$($env:USERNAME):(OI)(CI)F" /T /C
```

Confirm the ACL, available space, approved storage location, and the model folder before proceeding. Set the model-root value to the approved model folder without printing it:

```powershell
$modelRoot = 'C:\Users\63961\face_poc_models'
if (-not $modelRoot -or -not (Test-Path -LiteralPath $modelRoot -PathType Container)) {
    throw 'The approved face model folder is unavailable.'
}
```

The model root must remain outside the repository. The evaluator's socket guard is Python-level only. Before a real-data run, an administrator must block outbound traffic for the exact face-venv interpreter:

```powershell
New-NetFirewallRule -DisplayName 'InSighter face evaluator outbound block' `
    -Direction Outbound -Program $facePython -Action Block -Profile Any
```

Do not paste participant images or identifiers into chat. Do not point the evaluator at the repository, a production database, or an unapproved photo folder.

## Pilot layout check

The minimum is 10 participants for the default 80/20 mode and 20 for identity-disjoint 50/50 calibration. Each participant needs at least six photos spanning at least two capture sessions. The split also needs at least four template-session images and at least one separate probe-session image; use ten images across two sessions for a balanced generated dry-run. Record the session label at capture time; do not infer it later. The session manifest and group map are side files outside both the data folder and repository. Group-map labels must be anonymous categories, never names, initials, account identifiers, or participant codes.

Use a generated disposable dataset for dry-runs. The runbook example below assumes 12 synthetic participant folders with ten generated images each, five from each of two sessions:

```powershell
$data = Join-Path $runRoot 'generated-data'
$sessions = Join-Path $runRoot 'sessions.json'
$groups = Join-Path $runRoot 'groups.json'
$result = Join-Path $out 'pilot-metrics.json'
$layoutCommand = "& '$facePython' scripts\face_eval.py --data '$data' --check-layout"
& 'C:\insighter_runlog\run.ps1' -Command $layoutCommand `
    -DatabasePath (Join-Path $runRoot 'throwaway.sqlite3') `
    -Port 5067 -UserProfile $profile `
    -ExtraEnv @{}

$planCommand = "& '$facePython' scripts\face_eval.py --data '$data' --sessions '$sessions' --groups '$groups' --seed 2026 --check-plan"
& 'C:\insighter_runlog\run.ps1' -Command $planCommand `
    -DatabasePath (Join-Path $runRoot 'throwaway.sqlite3') `
    -Port 5067 -UserProfile $profile `
    -ExtraEnv @{}
```

`--check-plan` validates participant/photo counts, image headers, seed, sessions, and optional group mapping without loading models. The session manifest is a JSON object keyed by the exact synthetic folder and image names; every image maps to the session label recorded at capture time. For example:

```json
{
  "synthetic-person-001": {
    "generated-001.png": "session-a",
    "generated-002.png": "session-a",
    "generated-003.png": "session-a",
    "generated-004.png": "session-a",
    "generated-005.png": "session-a",
    "generated-006.png": "session-b",
    "generated-007.png": "session-b",
    "generated-008.png": "session-b",
    "generated-009.png": "session-b",
    "generated-010.png": "session-b"
  }
}
```

The group-map file is a JSON object mapping every participant folder to an anonymous category, for example `{"synthetic-person-001":"cohort-a"}`. Do not put participant names or codes in the labels.

## Full evaluation

Run only after the layout check passes and the partner has approved the exact image set, procedure, retention, and output location. Use a fresh run folder for each attempt.

```powershell
$fullCommand = "& '$facePython' scripts\face_eval.py --data '$data' --out '$result' --sessions '$sessions' --groups '$groups' --seed 2026 --overwrite"
& 'C:\insighter_runlog\run.ps1' -Command $fullCommand `
    -DatabasePath (Join-Path $runRoot 'throwaway.sqlite3') `
    -Port 5067 -UserProfile $profile `
    -ExtraEnv @{ INSIGHTER_FACE_MODEL_ROOT = $modelRoot }
```

The evaluator runs offline and reports aggregate metrics; it does not log in to the desktop application or enroll a production user. Keep all generated reports in the locked `$out` folder. Do not send raw images, templates, secrets, or participant labels back for review.

## Sample-size arithmetic and interpretation limits

The table gives the smallest total participant count `N` for each evaluator
pair-count condition. `q` is probe photos per person after the session split.
The generated manifests use 4/2 photos for 6 photos over two sessions, 4/4
for 8 over two sessions, and 5/5 for 10 over two sessions. For three sessions
they use 2/2/2, 3/3/2, and 4/3/3, respectively. The evaluator selects the
smallest session component as probe and uses the seed to break ties. Verify
actual allocations with `--check-plan` and `--validate-split`.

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

These are arithmetic minima, not recommended pilot sizes. The evaluator uses
`k = floor(0.8N)` and `h = N-k` for 80/20, or `k = floor(N/2)` and `h=N-k`
for 50/50. Calibration impostor scores are `q*k*(k-1)`; held-out genuine
scores are `q*h`; held-out impostor scores are `q*h*(h-1)`. A threshold is
resolvable at 1e-3 with at least 1,000 calibration impostor scores, and EER is
reported only with at least 30 genuine scores. The last column is the
pair-count arithmetic for 3/n with at least 3,000 held-out impostor pairs.
Odd 50/50 cohort sizes use the evaluator's floor split and differ by one
participant.

The pair counts are not independent trials: scores reuse participants,
templates, images, and sessions. Therefore 3/n computed from pair counts is
not a defensible population FAR claim. Synthetic-data runs validate input
handling and split behavior only; they say nothing about recognition accuracy,
liveness, demographic performance, or a production threshold. A defensible
pilot requires written partner approval and DPO review, informed consent and
withdrawal procedures, a prespecified model/threshold protocol, and held-out
identities never used for tuning. Collect only approved captures across
independently recorded sessions and realistic approved variation in camera,
distance, lighting, pose, and ordinary appearance. Record session labels at
capture time. The five-person group floor is a disclosure safeguard, not a
power guarantee; plan uncertainty by participant and session, not by pair
count. Do not recruit until the partner's written answers and DPO review are
complete.

## What to paste back

Paste only the command's final success/failure line, sanitized aggregate run summary, elapsed time, aggregate metrics that contain no person/file/account/device identifiers, dependency versions, and any sanitized exception class/message. Confirm that the output stayed in the locked folder and whether approved cleanup completed.

Never paste images, the full report if it contains labels, database contents, credentials/secrets, full environment output, or identifiable file names. If uncertain whether a field identifies someone, omit it and ask the DPO.

## Manual camera check

The manual application camera test is blocked until Phase 4 provides the face packages in the app environment and the partner approves the procedure. Do not run it now. Its separate prerequisites and result table are in [manual-camera-test-script.md](./manual-camera-test-script.md).

## Generated-image command dry-run

Before any pilot, run the exact layout, plan, and full commands above against a disposable generated 12-person dataset. Keep every generated image, sidecar, output, temporary profile, and throwaway database under the disposable run root. Do not use participant files, the real profile database, or any real image. A model-load failure is reported by category; do not install packages or bypass a failure. The generated full run is a command-path check only, not evidence about recognition accuracy or a threshold.

Generated-data dry-run completed through the wrapper: 12 synthetic participants, 120 generated images, 10 images per participant across two sessions. `--check-layout` reported 12 participants and zero layout errors; `--check-plan` reported 12 participants, 120 source images, and two sessions per participant with no errors. The full command completed with final stdout line `{"error_categories": 0, "images": 120, "people": 12, "status": "complete"}`. Noise images produced no face metrics; this validates the CLI/model-loading path only, not recognition performance.
