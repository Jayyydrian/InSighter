# Retention and deletion plan

All periods below are placeholders. Partner and DPO must set and approve each period
and the final deletion deadline before collection. Until then, real-photo work is
blocked.

| Data item | Retention period | Location / handling | Deletion evidence |
|---|---|---|---|
| Raw photos and coded filenames | `<PARTNER/DPO TO SET>` | Locked data folder; no sync or backup. | Inventory, approved deletion record, and authorized reviewer check. |
| Signed consent forms | `<PARTNER/DPO TO SET>` | Separate restricted location. | Form inventory and deletion record, subject to legal/partner requirements. |
| Code-only consent register | `<PARTNER/DPO TO SET>` | External control folder; restricted. | Deletion record after withdrawal/close-out decision. |
| Code-to-person key | `<PARTNER/DPO TO SET>` | Separate restricted store; never in repository/data/output. | Independent confirmation by key custodian. |
| Aggregate results | `<PARTNER/DPO TO SET>` | Restricted output folder; human reviewed. | Output inventory and deletion record. |
| Run logs | `<PARTNER/DPO TO SET>` | Restricted location; counts/categories only. | Log inventory and deletion record. |
| Disposable folders and temp files | `<END OF RUN OR PARTNER/DPO TO SET>` | Dedicated disposable profile/temp/output area. | Before/after inventory and cleanup record. |
| Model files and authorization records | `<PARTNER/DPO TO SET>` | External controlled locations; retain license/approval evidence as agreed. | Custodian records disposal or approved continued retention. |

## Windows SSD deletion limitations

Ordinary file deletion removes directory entries and asks Windows/storage to release
space; it does **not** prove that every SSD flash cell, wear-leveling remnant, TRIM
queue, shadow copy, cache, backup, or prior copy has been overwritten. Do not describe
`Remove-Item` as secure erasure. Full-volume encryption enabled before collection, with
approved key custody, plus deletion of the authorized folder and any approved
cryptographic-key disposal can reduce exposure; it still does not by itself prove every
copy or key is gone. The partner and DPO must approve the actual method and evidence.

The following ordinary deletion command is provided only as a **UNVERIFIED** template.
Do not paste a real path into chat. Before use, an authorized operator must resolve the
exact approved folder, verify it is not a root or shared parent, confirm the instruction
and schedule, and record the deletion:

```powershell
$ApprovedPath = '<EXACT_APPROVED_DISPOSABLE_OR_DATA_FOLDER>'
if ((Test-Path -LiteralPath $ApprovedPath -PathType Container) -and
    $ApprovedPath -notin @('<REPOSITORY_ROOT>', '<DATA_VOLUME_ROOT>')) {
    Remove-Item -LiteralPath $ApprovedPath -Recurse -Force
}
```

The guard above is illustrative, not a complete safety proof: string comparisons do
not establish that a resolved path is safe. Have the operator independently inspect
the resolved path before running deletion. The command has not been run on any pilot
data, and it does not securely erase SSD media.

## Withdrawal and suspension

On withdrawal, stop processing that code, isolate related files, notify the designated
partner/DPO roles, and follow their written direction about deletion or preservation.
On authorization suspension, stop all pilot processing, disable the gate by setting
the controlled authorization status to suspended, secure and isolate data, notify the
partner/DPO, and **do not delete until the partner instructs**. The partner authorization
owner and DPO decide whether to preserve, delete, or resume; document who made the
decision.

## Deletion log template

```text
Run/reference: <APPROVED_REFERENCE>
Data category: <CATEGORY>
Approved retention deadline: <YYYY-MM-DD>
Instruction received from role: <ROLE>
Deletion date/time: <YYYY-MM-DDThh:mm:ssZ>
Location identifier (kept in restricted log, not chat): <CONTROLLED_LOCATION_REFERENCE>
Method and limitations: <METHOD; SSD LIMITATIONS ACKNOWLEDGED>
Backups/copies checked: <YES/NO; EVIDENCE REFERENCE>
Operator role: <ROLE>
Independent reviewer role: <ROLE>
Exceptions or remaining copies: <FACTS ONLY>
Decision on exceptions: <ROLE AND APPROVAL REFERENCE>
```
