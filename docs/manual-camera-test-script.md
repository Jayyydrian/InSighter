# Manual Desktop Camera Test Script

Draft for an approved, isolated pilot only. This is not authorization to enable face login or collect participant data. Do not run until Phase 4 installs the already-approved face packages in the application environment and the partner approves the test build, consent process, and data handling. Keep face login off outside the disposable test; the threshold value below is **not a recommendation**.

## Preconditions and isolation

1. Use a consenting adult test participant, a throwaway local account, and a disposable profile under a locked non-root folder. Do not change the live shell's `USERPROFILE`.
2. The app environment must already contain the required face packages (Phase 4). Do not install packages as part of this test.
3. In the wrapper's child environment, set `INSIGHTER_FACE_LOGIN=1`, `INSIGHTER_FACE_KEY` to a disposable test-only key, `INSIGHTER_FACE_MODEL_ROOT` to the approved model folder, and `INSIGHTER_FACE_THRESHOLD` to a disposable test-only value. The threshold is **not a recommendation** and must not be copied into normal configuration.
4. The wrapper parameters include `-DatabasePath`, `-Port`, `-UserProfile`, and `-ExtraEnv`. Use `-ExtraEnv` to pass the four `INSIGHTER_FACE_*` settings; do not clear unrelated evaluator-required variables.
5. Before starting, verify the locked folder ACL, the throwaway database path, and the unused port. Confirm no bystander is in camera view.

Example setup and launch:

```powershell
$runId = Get-Date -Format 'yyyyMMdd-HHmmss'
$runRoot = Join-Path $env:USERPROFILE ".insighter\camera_checks\$runId"
$profile = Join-Path $runRoot 'profile'
New-Item -ItemType Directory -Force -Path $profile | Out-Null
icacls $runRoot /inheritance:r /grant:r "$($env:USERNAME):(OI)(CI)F" /T /C
$cameraTestDb = Join-Path $runRoot 'camera-test.sqlite3'
$cameraPort = 5071
$faceEnvironment = @{
    INSIGHTER_FACE_LOGIN = '1'
    INSIGHTER_FACE_KEY = '<disposable-test-only-key>'
    INSIGHTER_FACE_MODEL_ROOT = '<approved-model-folder>'
    INSIGHTER_FACE_THRESHOLD = '<disposable-test-value-not-a-recommendation>'
}
& 'C:\insighter_runlog\run.ps1' -Command 'python desktop_app\main.py' `
    -DatabasePath $cameraTestDb -Port $cameraPort -UserProfile $profile `
    -ExtraEnv $faceEnvironment
```

The placeholders above must be replaced only in the disposable test environment. Never paste key or threshold values into chat or logs. Confirm the app reports the throwaway path and the wrapper's repository/real-profile existence checks remain unchanged. Stop if anything is unexpected.

## Test steps and results

| # | Action | Expected result | Result (pass/fail, sanitized note) |
|---|---|---|---|
| 1 | Enroll the consenting throwaway account. Confirm the permission prompt and camera-on indicator before capture. | Enrollment completes only after the requested prompts; the account is in the throwaway database. | |
| 2 | Sign out, then log in with the enrolled test account and approved camera flow. | The consenting test participant is accepted; no image/template appears in UI or logs. | |
| 3 | Start capture and cancel before completion; watch the camera light. | Capture cancels, authentication fails closed, and camera releases within the documented grace period. | |
| 4 | Start another capture and exit normally while the camera is opening. Do not force-kill. | Normal exit completes, camera is released, and no new capture/authentication succeeds after exit. | |
| 5 | In OBS, start the virtual camera and confirm its device index is 0. Launch with `-ExtraEnv @{ INSIGHTER_CAMERA_INDEX = '0' }`. | Preview uses the expected OBS source at index 0. | |
| 6 | Deny camera access in Windows privacy settings, then attempt enrollment/capture. Restore permission after recording. | Recoverable permission error; enrollment/login cannot succeed without frames. | |
| 7 | Attempt login with a different consenting test face, not a photograph or an unconsenting person. | Wrong face is rejected without disclosing stored template or account details. | |
| 8 | Use the configured password fallback after camera denial/error. | Only the correct password authenticates and existing protections remain effective. | |
| 9 | On the throwaway account, make only the minimum approved invalid attempts to reach lockout, then stop. | Existing lockout/rate limiting applies; there is no biometric bypass. | |

## Closeout

- Sign out and close normally; confirm the camera indicator is off.
- Retain only the completed results table and approved aggregate timings in the locked folder.
- Never paste raw images, templates, database files, account names, passwords, secrets, or complete logs.
- Follow DPO-approved retention and deletion; record completion without retaining deleted material.
