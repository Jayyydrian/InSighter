# Face evaluation protocol — version 0.1 (for partner approval)

**Draft only.** “Willing to consider” is not authorization. No approved protocol or DPO
review exists. Do not collect or process real photographs under this draft.

## Purpose

Evaluate two fixed face-recognition model stacks on a consented, code-labeled,
identity-disjoint dataset, using session-separated templates and probes. Report
aggregate detection/inference timing and aggregate recognition metrics only. This is a
controlled research evaluation, not deployment approval or a claim of production
accuracy.

## Permitted activities — only

1. Extract embeddings in memory with the fixed `buffalo_l` stack and the fixed
   `auraface_yunet` stack (AuraFace recognition with YuNet detection).
2. Construct templates in memory from the designated template-session images.
3. Calibrate a threshold from the calibration cohort only.
4. Compute the evaluator's aggregate metrics on the held-out identity cohort.
5. Measure model load, detection, alignment, embedding, and request timing on the
   approved evaluation host.

## Explicit non-activities

No model training, fine-tuning, weight updates, or training-data creation; no dataset,
image, crop, embedding, template, or participant-level result sharing; no public
demonstrations; no commercial use; no re-identification or attempts to identify anyone;
no deriving age, gender, ethnicity, health, emotion, or any other attribute; and no use
outside the approved protocol. Do not use real photos until the approval block below is
completed and the gate has active, non-placeholder authorization and DPO references.

## Data and derived-data categories

| Category | Examples | On-disk treatment |
|---|---|---|
| Raw inputs | Adult participants' JPEG/PNG face photographs; pseudonymous participant codes; filenames; capture-session labels; optional group codes. | Locked, non-synced data folder outside the repository. Session/group maps and code-only register stay in the restricted control folder. The separate code-to-person key is outside both. |
| Consent/administrative data | Signed consent forms, consent date, form version, withdrawal status, authorization references. | Forms and key are held separately with role-restricted access. Gate register contains participant codes only, not names. |
| Transient derived values | Decoded pixels, crops, embeddings, templates, exact/perceptual hashes, scores and pair-level comparisons. | Evaluator may hold transient values in memory as required. It does not write embeddings, crops, templates, or hashes. Do not export pair-level or participant-level results. |
| Approved output | Aggregate counts, category errors, cohort-level metrics, and aggregate timing in JSON. | Separate output folder outside the repository and input data. A human reviews it before any sharing. |

Whether embeddings or aggregates are “derived data” for retention and authorization
purposes is an open question for the partner and DPO; treat them as controlled data
until answered.

## Model stacks and license limits

| Stack | Components | License/use constraint |
|---|---|---|
| `buffalo_l` | InsightFace buffalo_l detector/alignment/recognition stack. | Pretrained buffalo_l weights are non-commercial research use only. No commercial use. |
| `auraface_yunet` | AuraFace recognition (`glintr100.onnx`) with YuNet face detection. | AuraFace weights: Apache-2.0. YuNet weights: MIT. Retain the applicable notices. |

The approved authorization record must enumerate and hash the exact model-root files.
Do not download or update models during an evaluation run.
It must also record the exact Git commit and LF-normalized SHA-256 manifest for
`scripts/face_eval.py`, every `face_auth/*.py` file,
`desktop_app/face_camera.py`, and `requirements-face.lock.txt`. At run time, those
tracked files must be clean and match the manifest. Store the approval and DPO review
documents in the control folder as `partner-approval.pdf` and `dpo-review.pdf`; the
authorization record holds their SHA-256 hashes.

## Gate and enforcement limits

The gate is an operational pre-run check, not an enforcement mechanism. It verifies
the authorization record, approved source-file manifest, approval-document hashes,
model hashes, consent/session manifests, locations, and ACL results at the time it
runs. It cannot stop an operator from bypassing the gate, changing files afterward,
or invoking the evaluator directly. Approval-document hashes make the approval
traceable to particular file bytes; they do **not** authenticate who created or
approved those files.

Real enforcement depends on a separate standard Windows account that alone can read
the data and run the evaluator, restrictive data ACLs, the administrator-managed
outbound firewall rule for the evaluator interpreter, and independent human review.
The approved repository checkout, virtual environment, and model files must be
read-only to that account except where execution requires access. If those controls
cannot be set up and verified, do not process real photographs.

## Data flow and sharing

```text
approved collection + consent
        |
        v
locked, ACL-restricted photo folder (codes and capture-time session labels only)
        |
        v
offline evaluator (approved source manifest + fixed model hashes; firewall restricted)
        |
        v
aggregate JSON in separate restricted output folder
        |
        v
human review by authorized research personnel
        |
        +--> only partner/DPO-approved aggregates, and only to recipients they approve
        +--> never raw photos, crops, hashes, embeddings, templates, codes, or pair rows
```

No output is shared with an AI coding assistant unless the partner explicitly
authorizes that recipient and specifies whether a person must review first. See
[open questions](./open-questions-for-partner.md).

## Sample plan

All rows assume every image is usable after exclusions, images are distributed across
sessions as shown, the smallest session component is the probe (`q` probes per person),
and participant-level cohort splits are identity-disjoint. The 80/20 mode has at least
10 participants; the 50/50 mode has at least 20. Six photos per person and at least two
sessions are evaluator minimums; three sessions are preferable for capture diversity.

| Photos / sessions | Example session allocation | Held-out probes/person (`q`) | 80/20 participants for ≥1,000 calibration impostor pairs | 80/20 participants for ≥30 held-out genuine pairs | 80/20 participants for ≥3,000 held-out impostor pairs | 50/50 participants for ≥1,000 calibration impostor pairs | 50/50 participants for ≥30 held-out genuine pairs | 50/50 participants for ≥3,000 held-out impostor pairs |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| 6 / 2 | 2 + 4 | 2 | 29 | 71 | 196 | 46 | 29 | 79 |
| 6 / 3 | 2 + 2 + 2 | 2 | 29 | 71 | 196 | 46 | 29 | 79 |
| 8 / 2 | 4 + 4 | 4 | 22 | 36 | 136 | 34 | 20 | 55 |
| 8 / 3 | 2 + 3 + 3 | 2 | 29 | 71 | 196 | 46 | 29 | 79 |
| 10 / 2 | 5 + 5 | 5 | 19 | 26 | 121 | 30 | 20 | 49 |
| 10 / 3 | 3 + 3 + 4 | 3 | 24 | 46 | 161 | 38 | 20 | 65 |

The thresholds are pair-count resolution calculations: the evaluator needs at least
1,000 calibration impostor comparisons to resolve empirical FAR at `1e-3`; EER is
suppressed below 30 genuine held-out pairs; and `3/n` uses at least 3,000 held-out
impostor comparisons. Comparisons share identities and sessions and are not independent
trials. In particular, zero observed false accepts and a `3/n` bound do not establish a
population-level guarantee. Near-duplicate exclusions can reduce usable counts, so the
plan must be rerun with the actual generated layout before any approved collection.

## Roles

- **Partner authorization owner:** decides whether to approve, suspend, or resume.
- **DPO/privacy reviewer:** reviews necessity, notice, consent, retention, and safeguards.
- **Principal investigator:** owns protocol compliance and scope changes.
- **Consent lead:** obtains and records voluntary consent before capture.
- **Data steward:** controls coded data, registers, output, access, and deletion records.
- **System administrator:** configures/validates host ACL, encryption, and firewall.
- **Evaluator operator:** runs only the approved commands and reports only aggregate output.
- **Independent reviewer:** human-checks the output and any proposed sharing.

Names and the personnel roster are maintained outside this repository.

## Approval block — complete before any real-photo activity

| Approval | Reference | Approver role | Date |
|---|---|---|---|
| Partner protocol authorization | `<PARTNER_APPROVAL_REFERENCE>` | `<PARTNER_AUTHORIZATION_ROLE>` | `<YYYY-MM-DD>` |
| DPO/privacy review | `<DPO_REVIEW_REFERENCE>` | `<DPO_ROLE>` | `<YYYY-MM-DD>` |

**Authorization status:** `inactive` until both approvals and all open conditions are
resolved. A filled document alone is not a technical authorization; the separate gate
record must also be active and valid.

## Version and change log

| Version | Date | Change |
|---|---|---|
| 0.1 | `<DATE>` | Initial draft for partner and DPO review; not approved. |

Any change to purpose, activities, models, data, recipients, retention, or safeguards
requires documented partner and DPO review before use.
