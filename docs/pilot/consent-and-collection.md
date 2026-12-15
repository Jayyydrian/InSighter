# Consent and collection procedure

This is a proposed procedure, not permission to collect. Do not collect or process
real photographs until the partner approves the protocol, the DPO completes review,
the notice and consent form are approved, and the gate is active.

## Before collection

1. Recruit adults only. Do not recruit minors.
2. Explain purpose, permitted activities, non-activities, risks, safeguards, retention,
   access roles, withdrawal process, and contact roles in understandable language.
3. Participation is voluntary. Declining or withdrawing must not affect employment,
   education, services, or standing with the partner.
4. Obtain and document affirmative consent before taking, receiving, or processing any
   photograph. Do not treat silence or continued participation as consent.
5. Assign a random code such as `P-<8 HEX CHARACTERS>`. Use codes only in data folders,
   filenames, session manifests, group maps, output, and the gate register.
6. Keep the code-to-person key in a separate, restricted location not in the repository,
   data folder, output folder, or AI assistant context.
7. Record a session label at capture time. Do not reconstruct labels later from memory.
   Record only a session code/label, not a person's name, in the evaluator manifest.
8. Capture only the minimum approved images and sessions. Avoid burst frames and
   background/context that is not needed for face evaluation.
9. Transfer directly to the locked data folder. Do not use email, consumer cloud,
   removable media, shared chat, or a synchronized folder.
10. Record the consent code, consent date, form version, and withdrawn flag in the
    code-only register. Keep signed forms separately under the approved access and
    retention rules.

## Consent-register format

`consent-register.json` is held in the external control folder. It has no name or direct
identifier fields:

```json
{
  "participants": [
    {
      "code": "P-<8 HEX CHARACTERS>",
      "consent_date": "<YYYY-MM-DD>",
      "form_version": "<APPROVED_FORM_VERSION>",
      "withdrawn": false
    }
  ]
}
```

The angle-bracket values above are placeholders and must be replaced in the controlled
copy. The pre-run gate rejects malformed codes, missing/extra entries, invalid dates,
withdrawn entries, and missing consent.

## Withdrawal

1. Stop collecting and processing that participant's data immediately.
2. Mark the code withdrawn in the restricted register. Do not put a name or explanation
   in the evaluator folder or logs.
3. Isolate that participant's raw images and any associated temporary material so they
   cannot enter another run.
4. Notify the partner authorization owner, principal investigator, and DPO contact
   through the approved channel.
5. Follow the partner/DPO instruction on deletion, preservation, and already-produced
   aggregates. Record the decision and deletion actions. Do not assume that deletion
   from one folder removes copies, backups, or SSD remnants.
6. Re-run the gate before any later evaluation. A withdrawn code must make the gate
   fail; do not silently omit the withdrawal record.
