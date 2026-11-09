# Face Pilot Data-Handling Checklist

This checklist is a draft for a capstone pilot, not legal advice. Obtain the partner DPO's approval under the Philippine Data Privacy Act before recruiting participants or collecting face data. The DPO must confirm the applicable classification, notices, lawful basis, safeguards, retention, and deletion duties; this document makes no legal classification.

## Before collection

- [ ] Written partner and DPO approval covers the pilot purpose, data items, access, retention, deletion, and withdrawal.
- [ ] The participant has received the consent notice and has affirmatively agreed before any capture.
- [ ] The pilot uses only the minimum number of participants, frames, and derived values needed for the approved evaluation.
- [ ] Keep face-login disabled and the configured threshold unchanged except during a separately approved Phase 4 manual test using a throwaway environment; its test-only threshold is not a recommendation.
- [ ] A designated non-root output folder has been created and access restricted to the approved project staff.
- [ ] A throwaway database path and unused test port are selected for any application-backed camera test. Never use a real account database.
- [ ] The exact scripts, dependency availability, device, and procedure have been reviewed without opening or reusing an existing photo folder.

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
