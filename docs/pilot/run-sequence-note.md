# Required pilot run sequence — note for the runbook

This note supplements, and does not edit, `docs/face-pilot-drafts`. It is not approval
to use real photos. The partner protocol, DPO review, consent, safeguards, and gate
authorization must all be active before any real-data command.

Use the face virtual-environment Python and the approved external paths. Execute every
child command through the isolation wrapper with distinct disposable database, port,
and profile arguments. Replace placeholders locally; do not paste real paths, names,
codes, manifests, images, or secrets into chat. The examples below use
`<WRAPPER_SCRIPT>`, `<FACE_VENV_PYTHON>`, `<ISOLATION_ROOT>`, and `<APPROVED_ROOT>`
as local placeholders.

1. **Gate first.** From the repository root, run the gate as the first child through
   the wrapper. It must exit 0. It prints only participant/photo counts and category
   errors. A failure means stop; do not proceed. Its authorization must record the
   exact source commit and hashes, plus hashes for `partner-approval.pdf` and
   `dpo-review.pdf` in the external control folder.

   ```powershell
   & "<WRAPPER_SCRIPT>" -Command '& "<FACE_VENV_PYTHON>" scripts\pilot_gate.py --control-folder "<APPROVED_ROOT>\control" --data-folder "<APPROVED_ROOT>\data" --output-folder "<APPROVED_ROOT>\output" --model-root "<APPROVED_ROOT>\models"' -DatabasePath "<ISOLATION_ROOT>\gate.sqlite3" -Port 62401 -UserProfile "<ISOLATION_ROOT>\profile-gate"
   ```
2. **Check layout.** Run:

   ```powershell
   & "<WRAPPER_SCRIPT>" -Command '& "<FACE_VENV_PYTHON>" scripts\face_eval.py --data "<APPROVED_ROOT>\data" --check-layout' -DatabasePath "<ISOLATION_ROOT>\layout.sqlite3" -Port 62402 -UserProfile "<ISOLATION_ROOT>\profile-layout"
   ```

3. **Check plan.** Use the control-folder session manifest, group map, and approved
   seed. `--check-plan` must pass before inference:

   ```powershell
   & "<WRAPPER_SCRIPT>" -Command '& "<FACE_VENV_PYTHON>" scripts\face_eval.py --data "<APPROVED_ROOT>\data" --sessions "<APPROVED_ROOT>\control\sessions.json" --groups "<APPROVED_ROOT>\control\groups.json" --seed <APPROVED_SEED> --check-plan' -DatabasePath "<ISOLATION_ROOT>\plan.sqlite3" -Port 62403 -UserProfile "<ISOLATION_ROOT>\profile-plan"
   ```

4. **Evaluate.** Specify the approved model root, output JSON outside the data and
   repository, approved session/group maps, seed, and mode. Use `--overwrite` only
   when the prior output is inventoried and its overwrite is authorized:

   ```powershell
   & "<WRAPPER_SCRIPT>" -Command '& "<FACE_VENV_PYTHON>" scripts\face_eval.py --data "<APPROVED_ROOT>\data" --sessions "<APPROVED_ROOT>\control\sessions.json" --groups "<APPROVED_ROOT>\control\groups.json" --seed <APPROVED_SEED> --out "<APPROVED_ROOT>\output\aggregate.json" --overwrite' -DatabasePath "<ISOLATION_ROOT>\evaluate.sqlite3" -Port 62404 -UserProfile "<ISOLATION_ROOT>\profile-evaluate"
   ```

   For identity-disjoint 50/50 calibration, add
   `--identity-disjoint-calibration`; this mode requires at least 20 participants.
   The standard 80/20 mode requires at least 10. Every participant needs at least six
   photos across at least two separately labeled sessions. Session labels must be
   recorded at capture time.
5. **Human review.** An authorized human reviews the aggregate JSON for protocol
   compliance and unsupported conclusions before any approved sharing. Do not give
   the output to an AI assistant unless the partner answers question 1 affirmatively
   and specifies review/recipient rules.
6. **Deletion record.** Inventory the run's approved data/output/temp categories and
   enter the run, retention deadline, deletion instruction, method limitations, and
   reviewer in the restricted deletion log. Follow the partner's schedule; do not
   delete on suspension until instructed.

The `<FACE_VENV_PYTHON>` placeholder means the exact face-venv interpreter path, not
whichever Python happens to be on `PATH`. The `--identity-disjoint-calibration` option
must be included in both plan check and evaluation when that mode is approved.
The gate compares the approved Git commit and LF-normalized source-file manifest;
`scripts/face_eval.py` remains unchanged and is one entry in that manifest. There is
a time-of-check/time-of-use gap
between a pre-run gate and a later evaluator invocation; do not edit or replace the
evaluator or model files between the gate and the run.
