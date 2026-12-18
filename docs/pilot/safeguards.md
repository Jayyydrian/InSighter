# Technical and organizational safeguards

**Not authorization.** Test the following only on disposable generated folders until
the partner and DPO approve the protocol. Keep all real data outside the repository,
outside synchronized storage, and outside removable media.

## Folder placement

Use locally attached, approved, encrypted storage. The data folder, external control
folder, model root, and output folder must be separate; all must be outside the
repository. Do not use OneDrive, Dropbox, Google Drive, iCloud Drive, network shares,
USB/removable drives, or any path with a known sync-root marker. The gate checks common
sync-root names and Windows drive type; that check cannot identify every third-party or
custom sync client.

Example paths below are placeholders:

```powershell
$Repo = '<REPOSITORY_ROOT>'
$Data = '<LOCAL_ENCRYPTED_DRIVE>\face_eval_data'
$Control = '<LOCAL_ENCRYPTED_DRIVE>\face_eval_control'
$Output = '<LOCAL_ENCRYPTED_DRIVE>\face_eval_out'
$ModelRoot = '<LOCAL_ENCRYPTED_DRIVE>\face_models'
```

## Separate operator account and ACLs

The preferred enforcement boundary is a dedicated **standard local Windows account**
used only to run the approved evaluator. It should be the only non-administrator
principal granted read access to the data folder. The repository checkout, face
virtual environment, and model files should be installed at a shared read-only path
such as `C:\insighter_pilot\tools`, readable and executable by that account. Python
virtual environments contain absolute paths; create/recreate them at their final
shared location rather than copying an existing venv there.

The account-creation and ACL commands below are **UNVERIFIED**. They were not run.
Have the system administrator review them, verify the resulting local groups and
effective ACLs, and confirm that administrative recovery remains possible before
using them. Do not copy these commands into a live environment without that review.

UNVERIFIED account-creation template:

```powershell
$OperatorName = '<LOCAL_OPERATOR_ACCOUNT>'
$OperatorPassword = Read-Host -AsSecureString
New-LocalUser -Name $OperatorName -Password $OperatorPassword `
    -Description 'Restricted face evaluation operator'
Get-LocalGroupMember -Group 'Administrators'
```

UNVERIFIED ACL templates (run only after administrator review, on the exact approved
folders):

```powershell
$Account = "$env:COMPUTERNAME\<LOCAL_OPERATOR_ACCOUNT>"
$Data = 'C:\face_eval_data'
$Tools = 'C:\insighter_pilot\tools'
icacls $Data /reset /T /C
icacls $Data /inheritance:r /T /C
icacls $Data /grant:r "$($Account):(OI)(CI)F" /T /C
icacls $Tools /grant "$($Account):(OI)(CI)RX" /T /C
icacls $Data /T /C
icacls $Tools /T /C
```

The data ACL template changes permissions recursively and can disrupt existing
access; the tools command grants read/execute but does not remove other principals.
The administrator must verify every entry, including children, before processing.
The gate's `--check-acl` checks the current account and fails on extra principals,
inherited ACEs, or unparseable output. It does not authenticate the account or replace
the administrator's effective-access review.

The earlier disposable-folder attempt returned `Access is denied`; a current-user-only
ACL could not be verified here. To check the intended real folder yourself, from the
approved checkout and face venv, run the following as the intended operator account:

```powershell
& '<FACE_VENV_PYTHON>' scripts\pilot_gate.py --check-acl C:\face_eval_data
```

Expected output is a status (`PASS`, `FAIL`, or `UNVERIFIED`) and numeric counts only.
Do not treat `UNVERIFIED` as a pass.

## Check disk encryption

This machine is Windows 11 Home. Full BitLocker management is probably unavailable
in this edition; Windows **Device encryption** may be available depending on hardware
and account/device state (**UNVERIFIED**). Check **Settings → Privacy & security →
Device encryption**; also check **Settings → System → About** to confirm the edition.

```powershell
$Drive = (Get-Item -LiteralPath $Data).PSDrive.Name + ':'
Get-BitLockerVolume -MountPoint $Drive |
    Select-Object MountPoint, VolumeStatus, ProtectionStatus, EncryptionPercentage
manage-bde -status $Drive
```

Do not collect unless encryption is confirmed active for the data volume and recovery
key custody is approved. The status commands and Device encryption availability are
**UNVERIFIED** on the intended pilot setup. If neither full BitLocker nor Device
encryption is available, do not process real photographs on this machine; request
administrator-provisioned storage or a managed device with approved full-volume
encryption. Do not substitute removable media, cloud storage, or an unencrypted disk.

## Offline evaluator and firewall

The evaluator includes a Python network guard. In addition, an administrator should
create an outbound block for the exact face virtual-environment interpreter before any
run:

```powershell
$Python = '<FACE_VENV>\Scripts\python.exe'
$RuleName = 'InSighter face pilot evaluator outbound block'
New-NetFirewallRule -DisplayName $RuleName -Direction Outbound `
    -Program $Python -Action Block -Profile Any
$Rule = Get-NetFirewallRule -DisplayName $RuleName -ErrorAction Stop
$Rule | Select-Object DisplayName, Enabled, Direction, Action, Profile
Get-NetFirewallApplicationFilter -AssociatedNetFirewallRule $Rule |
    Select-Object Program
```

Confirm the rule is enabled, outbound, block, and points to the exact interpreter used
by the wrapper. Keep it in place for the whole evaluation and remove it only after
approved close-out. These firewall commands were **UNVERIFIED** here; they were not run
because that would change host firewall policy. A human administrator must verify the
result. The gate does not independently attest to firewall state, so this is a required
operator checklist item before the gate.

## Assistant access and human review

An AI assistant running under the operator's Windows account can potentially read
anything that account can read. Merely closing chat history does not remove that OS
access. Never open, upload, paste, index, summarize, or otherwise expose raw photos,
crops, embeddings, templates, code keys, consent forms, or participant-level outputs
to an AI assistant or other unapproved tool.

Preferred option: run the evaluator under the separate restricted operator account
and keep the assistant/editor closed for that account. Alternative, weaker option:
the partner may explicitly accept an operator procedure requiring the assistant to be
closed while the evaluator runs; state this residual same-user access risk plainly to
the partner and DPO. This is not a technical boundary.

Only after a person reviews an aggregate JSON, removes prohibited details, and the
partner/DPO explicitly approve both the content and recipient may approved aggregate
results be pasted to an assistant. Until those decisions are documented, do not share
even aggregates. Keep the approved research-personnel roster outside this repository.

## Output, logs, and backups

- Write only the aggregate evaluator JSON to the separately restricted output folder.
- Do not put output inside the repository or data folder.
- Human-review JSON before any approved sharing; retain only according to the signed
  schedule.
- Exclude raw data, consent forms, the consent register, code key, manifests, and
  disposable working folders from backups and sync clients. If the partner requires a
  backup, stop and obtain a separately approved encrypted backup and deletion schedule.
- Keep run logs limited to counts, category errors, timing, and approved run references.
  Do not record participant codes, filenames, data paths, model-root paths, or secrets.

## Optional file-access auditing

An administrator may review the local File System audit policy:

```powershell
auditpol /get /subcategory:"File System"
```

If folder-level auditing is required, the administrator must configure and verify the
appropriate SACL and audit policy through approved Windows administration procedures.
The optional audit setup was **UNVERIFIED** and was not enabled or tested here.

## Disposable-folder validation record

The ACL command attempt on a disposable generated folder returned `Access is denied`;
the separate-account setup, account/ACL templates, firewall rule, and encryption
availability remain **UNVERIFIED** and were not applied. No real data path or real
image was used. Sync detection was unit-tested with a synthetic marker; third-party
sync providers and removable-drive behavior on the eventual host remain **UNVERIFIED**.
