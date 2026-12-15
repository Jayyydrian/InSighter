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

## Restrict data-folder ACLs

Run in PowerShell as the intended data owner. These commands are intended only for the
disposable or approved data folder. Inspect every command's exit status and output;
do not continue if any `icacls` operation fails.

```powershell
$CurrentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
icacls $Data /reset /T /C
icacls $Data /inheritance:r /T /C
icacls $Data /grant:r "$($CurrentUser):(OI)(CI)F" /T /C
icacls $Data
```

The gate parses `icacls` output and the current `whoami` identity. Any unparseable ACL,
failed command, or ACE for another principal is a failure; the gate reports only a
category, not an account or path. They were attempted only on a disposable generated folder. The host returned
`Access is denied` during ACL inspection/reset, so a current-user-only ACL could not
be verified; these commands and their effects are **UNVERIFIED** here. Do not infer
success from an exit code alone. Have the system administrator verify every command
and resulting ACL before use.

## Check disk encryption

```powershell
$Drive = (Get-Item -LiteralPath $Data).PSDrive.Name + ':'
Get-BitLockerVolume -MountPoint $Drive |
    Select-Object MountPoint, VolumeStatus, ProtectionStatus, EncryptionPercentage
manage-bde -status $Drive
```

Do not collect if the volume is not fully encrypted with protection on. Ask the
authorized system administrator to enable and verify full-volume encryption, including
recovery-key custody, before reconsidering collection. Do not enable encryption or
change recovery-key handling without administrator and partner approval. The status
commands are **UNVERIFIED** on the approved future collection host.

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

## No assistant or third-party access to raw data

Never open, upload, paste, index, summarize, or otherwise expose raw photos, crops,
embeddings, templates, code keys, consent forms, or participant-level outputs to an AI
assistant, cloud service, or unapproved tool. The current question of whether an
aggregate JSON may be shared with an AI coding assistant is open; until answered, do
not share it either. Keep the approved research-personnel roster outside this
repository.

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

Tested in the generated-data worktree: ACL commands and gate ACL parsing on a disposable
folder only. No firewall rule, encryption change, real data path, or real image was
used. Sync detection was unit-tested with a synthetic marker; third-party/custom sync
providers and removable-drive behavior on the eventual host remain **UNVERIFIED**.
