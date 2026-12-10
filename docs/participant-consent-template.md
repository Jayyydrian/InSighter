# Participant Consent Template - Capstone Face-Authentication Pilot

This is a working template, not legal advice. Before recruitment or collection, the partner's data protection officer (DPO) must review the purpose, notices, legal basis, safeguards, retention, withdrawal process, and the project's obligations under the Philippine Data Privacy Act. Do not treat this template as a legal determination.

## Study and contact

- Project: [capstone project name]
- Partner organization: [organization]
- Student/research contact: [name and contact]
- Partner DPO/contact for privacy questions: [name and contact]
- Consent date: [date]
- Planned deletion date: [date]
- DPO-approved data-subject rights and process: [to be completed by partner DPO]
- DPO-approved contact for rights requests and privacy complaints: [name, role, email/phone, postal address]

## Purpose and voluntary participation

I have been told that this is a capstone prototype evaluation of face-authentication approaches. Participation is voluntary. I may decline any optional collection or withdraw by contacting the project contact above. The project will explain any practical effect of withdrawal before collection; no penalty will be imposed for declining.

Participation is limited to adults aged 18 or older. [Partner DPO: confirm the eligibility rule and approved age-verification process.]

## Capture and evaluation procedure

No real-photo capture or real-face camera test may begin until written partner approval, this notice's completion, and DPO review are documented. The partner has asked to continue exploring face recognition, but WebAuthn cannot prove a face was used and remains a disabled spike. Face sign-in stays disabled by default; password fallback remains available. The approved scope and administrator safeguards must be explained here before recruitment: [DPO/partner to complete].

The evaluation requires at least 10 participants for an 80/20 split or 20 for an identity-disjoint 50/50 split, at least six photos per participant, and at least two capture sessions per participant. The split also requires at least four template-session images and one separate probe-session image; a balanced generated-data dry-run should use ten images per participant, five per session. The operator records the anonymous session label at capture time. Session manifests and optional group maps are stored outside the photo folder; group labels must be anonymous categories, not names or participant codes.

The evaluator's sample-size table describes pair-count arithmetic only. Pair scores reuse participants and photos, so those counts do not represent independent people or independent trials and cannot establish a population false-accept rate. Generated-data checks validate the procedure, not recognition accuracy, liveness, demographic performance, or a production threshold. [Partner DPO: explain the approved limits of interpretation and any additional participant-facing disclosures before recruitment.]

Generated-data command examples (not authorization to run on real data):

```powershell
$facePython = 'C:\Users\63961\face_integration_env_v2\Scripts\python.exe'
$layoutCommand = "& '$facePython' scripts\face_eval.py --data '$data' --check-layout"
$planCommand = "& '$facePython' scripts\face_eval.py --data '$data' --sessions '$sessions' --groups '$groups' --seed 2026 --check-plan"
$fullCommand = "& '$facePython' scripts\face_eval.py --data '$data' --out '$result' --sessions '$sessions' --groups '$groups' --seed 2026 --overwrite"
```

Invoke only through `C:\insighter_runlog\run.ps1` with isolated `INSIGHTER_DB_PATH`, `INSIGHTER_PORT`, and `USERPROFILE`; supply `INSIGHTER_FACE_MODEL_ROOT` for the full run. The model root must be outside the repository. The socket guard is Python-level only; an administrator must block outbound traffic for the exact face-venv `python.exe` using:

```powershell
New-NetFirewallRule -DisplayName 'InSighter face evaluator outbound block' `
    -Direction Outbound -Program $facePython -Action Block -Profile Any
```

## What may be collected

Depending on the separately approved pilot procedure, the project may collect:

- face photographs or short camera frames captured for evaluation;
- derived face templates or embeddings used by the prototype;
- a temporary account identifier and authentication outcome;
- device, timing, and error information needed to evaluate the prototype.

The project will not collect an item unless the approved procedure requires it and I have been informed. The prototype's authentication outcome does not establish that a real-world identity has been verified.

## Storage, access, and use

The project will store approved pilot material only in the specifically designated, access-restricted project location. Access is limited to [roles/names]. The material will be used only for the capstone evaluation described above. Aggregate evaluation results may be shared with an AI coding assistant to help review the prototype; raw images, derived templates/embeddings, participant names, and other direct identifiers will not be shared with that assistant. Reports will exclude names, raw images, templates, and device identifiers. [Partner DPO: confirm this disclosure, the sharing boundary, and any additional recipients before use.]

Before participation, the partner DPO must complete the rights that apply, how they can be exercised, any applicable limits, and the response contact above. Do not recruit or collect data while these fields are incomplete.

## Retention and deletion

The planned deletion date is [date]. On or before that date, the project will delete collected images, templates, account mappings, and evaluation outputs from project-controlled storage, subject to the DPO-approved retention and backup procedure. Any exception will be explained here before participation: [none / describe].

## Withdrawal

To withdraw or request deletion, contact [project contact] by [method]. The project will explain which material can still be located and deleted, and any limits arising from prior aggregation or approved retention, before collection begins.

## Questions and acknowledgement

I have had the opportunity to ask questions and received answers I understand. I understand the purpose, data items, access, retention/deletion date, and withdrawal route above. I consent to the specifically described collection.

- Participant name or study code: [fill in on the approved consent form; do not put real participant data in this template]
- Signature: [signature]
- Date: [date]
- Person obtaining consent: [name and signature]

## Optional image-capture consent

Select one only after the procedure has been explained:

- [ ] I consent to the camera capture described in the approved pilot procedure.
- [ ] I do not consent to camera capture.

Do not begin capture unless the applicable consent and DPO review are complete.
