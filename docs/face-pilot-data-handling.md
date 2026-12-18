# Face Pilot Data-Handling Checklist

This checklist is a draft for a capstone pilot, not legal advice. Obtain the partner DPO's approval under the Philippine Data Privacy Act before recruiting participants or collecting face data. The DPO must confirm the applicable classification, notices, lawful basis, safeguards, retention, and deletion duties; this document makes no legal classification.

## Before collection

- [ ] Written partner and DPO approval covers the pilot purpose, data items, access, retention, deletion, and withdrawal.
- [ ] The participant has received the consent notice and has affirmatively agreed before any capture.
- [ ] The approved evaluation includes at least 10 participants for 80/20 mode or 20 for 50/50 mode, at least six photos per participant, and at least two sessions per participant.
- [ ] The session allocation leaves at least four template-session images and one separate probe-session image per participant; use ten images split 5/5 for a balanced generated-data dry-run.
- [ ] The session label is recorded at capture time for every photo; the external session manifest maps each participant folder and image filename to that label.
- [ ] Any external group map uses anonymous categories, never names, initials, account identifiers, or participant codes.
- [ ] Keep face-login disabled and the configured threshold unchanged except during a separately approved Phase 4 manual test using a throwaway environment; its test-only threshold is not a recommendation.
- [ ] A designated non-root output folder has been created and access restricted to the approved project staff.
- [ ] A throwaway database path and unused test port are selected for any application-backed camera test. Never use a real account database.
- [ ] The exact scripts, dependency availability, device, and procedure have been reviewed without opening or reusing an existing photo folder.
- [ ] The evaluator's model root is outside the repository, and the face interpreter is `C:\Users\63961\face_integration_env_v2\Scripts\python.exe`.
- [ ] An administrator has applied the outbound firewall block for that exact interpreter before any real-data run; the evaluator's socket guard alone is Python-level only.

For generated-data validation, use the evaluator's actual CLI and the wrapper; never substitute a real photo folder:

```powershell
$facePython = 'C:\Users\63961\face_integration_env_v2\Scripts\python.exe'
$layoutCommand = "& '$facePython' scripts\face_eval.py --data '$data' --check-layout"
$planCommand = "& '$facePython' scripts\face_eval.py --data '$data' --sessions '$sessions' --groups '$groups' --seed 2026 --check-plan"
$fullCommand = "& '$facePython' scripts\face_eval.py --data '$data' --out '$result' --sessions '$sessions' --groups '$groups' --seed 2026 --overwrite"
```

Invoke each command with `C:\insighter_runlog\run.ps1`, a disposable `INSIGHTER_DB_PATH`, `INSIGHTER_PORT`, and `USERPROFILE`; pass `INSIGHTER_FACE_MODEL_ROOT` only for the full run. `--check-plan` checks the seed, manifest, counts, headers, and group map without loading a model. Keep the sessions manifest and group map outside the data folder.

## Interpretation limits

The sample-size table in the runbook is arithmetic based on the evaluator's
actual session split and generated probe count. It is not a recruitment target
or a power analysis. Pair scores reuse participants, templates, photos, and
sessions, so a `3/n` value computed from held-out pair counts is not an
independent-trial FAR bound. A synthetic-data check validates the CLI and
split only; it cannot establish recognition accuracy, liveness, demographic
performance, or a production threshold. A defensible pilot needs a
prespecified protocol, a held-out identity cohort never used for tuning, and
uncertainty analysis at participant/session level. The group minimum of five
is a disclosure safeguard, not statistical power. Do not recruit until the
partner's written answers, consent materials, and DPO review are complete.

## During collection

- [ ] Confirm consent again immediately before capture; stop on request or discomfort.
- [ ] Do not capture bystanders. Do not copy images to email, chat, cloud storage, removable media, or a public repository.
- [ ] Keep source images separate from evaluation output. Do not put output inside the input dataset.
- [ ] Keep the throwaway database, temporary profile, logs, and outputs inside the designated restricted folder.
- [ ] Record only the run identifier, approved device category, aggregate timing, and errors needed for the pilot.
- [ ] Do not include names, account identifiers, raw images, templates, or secrets in pasted logs or reports.
- [ ] Stop immediately if data appears outside the designated folder, a real database is selected, or consent is unclear.

## After collection

- [ ] Share only a reviewed aggregate summary with the partner; remove participant labels and device identifiers.
- [ ] Reconcile the run folder contents against the approved data inventory.
- [ ] Delete raw images, templates, temporary database, logs, and outputs by the agreed deletion date; record completion without retaining the deleted material.
- [ ] Follow the DPO-approved process for backups and withdrawal requests.
- [ ] Report any unexpected access, disclosure, or retention to the partner DPO promptly under the approved incident procedure.
