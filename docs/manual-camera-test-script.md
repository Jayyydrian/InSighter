# Manual Desktop Camera Test Script

Draft for an approved, isolated pilot only. This is not authorization to enable face login, change a recognition threshold, or collect participant data. Keep face login off and the threshold unchanged until the partner responds and the pilot procedure is approved. Use only a consenting test participant and a throwaway local account.

## Preconditions and isolation

1. Use a disposable Windows profile and a locked folder below that profile, not a drive root:

   ```powershell
   $runId = Get-Date -Format 'yyyyMMdd-HHmmss'
   $runRoot = Join-Path $env:USERPROFILE ".insighter\camera_checks\$runId"
   $profile = Join-Path $runRoot 'profile'
   New-Item -ItemType Directory -Force -Path $profile | Out-Null
   icacls $runRoot /inheritance:r /grant:r "$($env:USERNAME):(OI)(CI)F"
   ```

2. Obtain consent, confirm the approved test build and account, and verify that no bystander is in camera view.
3. Before launch, clear inherited `INSIGHTER_*` settings, then set the disposable profile, throwaway database path, and unused port:

   ```powershell
   Get-ChildItem Env: | Where-Object Name -like 'INSIGHTER_*' | Remove-Item
   $env:USERPROFILE = $profile
   $env:INSIGHTER_DB_PATH = Join-Path $runRoot 'camera-test.sqlite3'
   $env:INSIGHTER_PORT = '5071'
   ```

4. Use the approved wrapper for the launch command. For example, with the launcher running from the repository root:

   ```powershell
   & 'C:\insighter_runlog\run.ps1' -Command 'python desktop_app\main.py' `
       -DatabasePath $env:INSIGHTER_DB_PATH -Port 5071 -UserProfile $profile
   ```

   Do not reuse any existing database. Confirm the wrapper's before/after existence checks and the app's printed selected path. If either check indicates an unexpected repository or real-profile database, stop before proceeding.

## Test steps

| # | Action | Expected result | Record |
|---|---|---|---|
| 1 | Enroll the consenting throwaway account using the approved test build. Confirm the camera permission prompt and visible camera-on state before capture. | Enrollment completes only after the requested prompts; the account is associated with the throwaway database. | Pass/fail; sanitized message; no username or image. |
| 2 | Sign out, then log in with the enrolled test account and the approved camera flow. | Correct participant is accepted; no face image or template appears in the UI or logs. | Pass/fail; elapsed time only. |
| 3 | Start a camera capture and cancel before completion. Watch the camera indicator/light. | Capture is cancelled, the request fails closed, and the camera is released within the application's documented release grace period. | Pass/fail; observed release time. |
| 4 | Start another capture and close the app while camera opening is in progress. Do not force-kill it. | Normal exit completes, camera is released, and no new capture or authentication succeeds after exit. | Pass/fail; whether the indicator turned off. |
| 5 | In OBS, start the virtual camera and confirm it is available as device index 0. Start the wrapper with `-ExtraEnv @{INSIGHTER_CAMERA_INDEX='0'}` for this step. | Preview uses the OBS virtual camera at index 0; the selected device is the expected source. | Pass/fail; source selection only, no screenshot. |
| 6 | In Windows Settings, deny camera access to the application, then attempt enrollment/capture. Restore permission only after recording the result. | A clear recoverable camera-permission error appears; no enrollment or login succeeds without frames. | Pass/fail; sanitized error class/message. |
| 7 | Attempt login with a different consenting test face, not a photograph or an unconsenting person. | The wrong face is rejected without revealing stored template or account details. | Pass/fail; do not retain the image. |
| 8 | Use the configured password fallback after camera denial or a camera error. | The approved fallback authenticates only with the correct password and remains subject to existing account protections. | Pass/fail; no password in notes. |
| 9 | On the throwaway account only, make the minimum approved number of invalid attempts needed to reach the configured lockout. Do not continue after lockout. | Further attempts are rate-limited/locked according to the existing policy; no biometric bypass occurs. | Pass/fail; sanitized retry/lockout timing. |

## Closeout

- Sign out, close the app normally, confirm the camera indicator is off, and do not stop or kill unrelated processes.
- Retain only the completed results table and approved aggregate timings in the locked run folder.
- Do not paste raw images, templates, database files, usernames, passwords, secrets, or complete logs.
- After DPO-approved retention, remove the throwaway database and run folder using the approved deletion process. Record completion without retaining the deleted material.
- This script is a draft. Do not run until the partner approves the test build, consent process, data handling, and use of the face-authentication feature.

For step 5, use the same launch command with this additional wrapper argument:

```powershell
-ExtraEnv @{INSIGHTER_CAMERA_INDEX='0'}
```
