# Face Pilot Runbook Draft

This is a draft for an approved capstone pilot only. Do not use real participant data until consent and partner DPO review are complete. Do not use an existing photo folder, production database, or drive-root output path. Keep face login off and leave the recognition threshold unchanged.

## Isolated run folder

Choose a unique run identifier and create an access-restricted folder below the operator's profile (not a drive root). The input dataset must be a separately approved folder and must not be inside the output folder.

```powershell
$runId = Get-Date -Format 'yyyyMMdd-HHmmss'
$runRoot = Join-Path $env:USERPROFILE ".insighter\pilot_runs\$runId"
$profile = Join-Path $runRoot 'profile'
$out = Join-Path $runRoot 'output'
New-Item -ItemType Directory -Force -Path $profile, $out | Out-Null
icacls $runRoot /inheritance:r /grant:r "$($env:USERNAME):(OI)(CI)F"
```

Confirm the ACL and approved storage location before proceeding. Do not paste participant images or identifiers into chat.

## Pilot layout check

Set `$data` to the approved dataset root. It must not be the project repository, a drive root, or the output directory. Each person folder should contain only the consented pilot images required by the evaluation. The layout check does not authenticate anyone and does not change application settings.

```powershell
$data = 'C:\approved-pilot-data'
Get-ChildItem Env: | Where-Object Name -like 'INSIGHTER_*' | Remove-Item
$env:USERPROFILE = $profile
$env:INSIGHTER_DB_PATH = Join-Path $runRoot 'throwaway.sqlite3'
$env:INSIGHTER_PORT = '5067'
$layoutCommand = "python scripts\face_eval.py --data `"$data`" --out `"$out\pilot-layout.json`" --check-layout"
& 'C:\insighter_runlog\run.ps1' -Command $layoutCommand `
    -DatabasePath $env:INSIGHTER_DB_PATH -Port 5067 -UserProfile $profile
```

Use the repository's existing supported environment; do not install dependencies as part of the pilot run. Stop and report a missing dependency or failed layout check rather than bypassing it.

## Full evaluation

Run only after the layout check passes and the partner has approved the exact image set and procedure. Use a fresh run folder for each attempt.

```powershell
$fullCommand = "python scripts\face_eval.py --data `"$data`" --out `"$out\pilot-metrics.json`""
& 'C:\insighter_runlog\run.ps1' -Command $fullCommand `
    -DatabasePath $env:INSIGHTER_DB_PATH -Port 5067 -UserProfile $profile
```

The script evaluates the configured face recognizer offline; it does not log in to the desktop application or enroll a production user. Keep all generated reports in `$out`. Do not send raw images, templates, secrets, or participant labels back for review.

## What to paste back

Paste only:

1. the command's final success/failure line and aggregate run summary;
2. elapsed time and aggregate metrics from the generated report, after checking that no person, file, account, or device identifier is present;
3. dependency versions and any sanitized exception type/message;
4. whether the report remained inside the restricted run folder and whether cleanup completed.

Do not paste image data, the full report if it contains labels, full environment output, database contents, or credentials. If uncertain whether a field identifies someone, omit it and ask the DPO.

## Manual camera check

This standalone PyQt dialog check captures frames in memory only and does not start the backend, open a database, save frames, or perform face matching. The isolated database path and port below are set in case the approved application camera flow is later tested; this standalone check does not consume them. Use a throwaway device and obtain consent before starting. Cancel if the camera preview includes anyone else.

Run from the repository root in an environment where the already-approved PyQt and OpenCV dependencies are present:

```powershell
Get-ChildItem Env: | Where-Object Name -like 'INSIGHTER_*' | Remove-Item
$env:USERPROFILE = $profile
$env:INSIGHTER_DB_PATH = Join-Path $runRoot 'camera-throwaway.sqlite3'
$env:INSIGHTER_PORT = '5068'
@'
from PyQt6.QtWidgets import QApplication
from desktop_app.face_camera import OpenCVCamera
from desktop_app.camera_capture_dialog import capture_camera_frames

app = QApplication([])
camera = OpenCVCamera()
try:
    frames = capture_camera_frames(
        camera,
        ["Look at the camera", "Turn slightly left", "Turn slightly right"],
    )
    print(f"Captured {len(frames)} frames in memory; no files were written.")
finally:
    camera.close()
'@ | python -
```

The dialog must be cancelled if consent is withdrawn or the wrong camera is selected. Confirm the final message reports three in-memory frames; do not add a save step. If a real backend-backed flow is later needed, obtain approval first, start it with a new throwaway database and port, and verify those exact paths before use.
