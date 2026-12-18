# Suspension and incident response

The partner may suspend authorization if privacy or security conditions are violated.
Treat the partner's **written suspension notice** as effective immediately.

## Suspension procedure

1. On receipt of the written notice, stop the evaluator and all collection, access,
   analysis, and sharing immediately.
2. The operator sets `authorization.status` to `suspended` in the external control
   folder and signs and dates the suspension/incident log entry. The gate's status
   check should reject subsequent pre-run checks; this does not block direct
   evaluator invocation.
3. Secure and isolate the data, output, and relevant logs; restrict access to the
   designated data steward and system administrator. Do not delete anything until
   the partner instructs.
4. Notify the partner authorization owner, DPO/privacy reviewer, principal
   investigator, and data steward through the approved contact channel.
5. Record only observed facts, timestamps, data categories, roles notified, and
   containment actions. Do not speculate about cause or identify participants in a
   general incident log.
6. The **partner decides whether data is deleted** and provides written direction on
   preservation, deletion, corrective action, and any future resumption. Do not
   delete on suspension before that instruction. Require a new active authorization
   before resuming.

## Incident log template — facts only

```text
Incident reference: <CONTROLLED_REFERENCE>
What happened (observed facts only): <FACTS>
When detected (UTC): <YYYY-MM-DDThh:mm:ssZ>
When it occurred (if known; otherwise unknown): <TIME OR UNKNOWN>
Data categories involved (no participant names/codes): <CATEGORIES>
Who knew (roles and notification times): <ROLE; TIME>
What was done (containment and stop actions): <FACTS>
Partner/DPO notified: <ROLE; TIME; CHANNEL REFERENCE>
Who decided next steps: <PARTNER/DPO ROLE; DECISION REFERENCE>
Deletion/preservation instruction: <PENDING OR REFERENCE>
Operator signature and date: <SIGNATURE; YYYY-MM-DDThh:mm:ssZ>
```
