# Suspension and incident response

The partner may suspend authorization if privacy or security conditions are violated.
Any partner suspension notice is treated as effective immediately, regardless of
whether the administrative JSON has yet been updated.

## Suspension procedure

1. Stop the evaluator and all collection, access, analysis, and sharing immediately.
2. The principal investigator records authorization status as `suspended` in the
   external control folder. The gate must refuse subsequent runs.
3. Secure and isolate the data, output, and relevant logs; restrict access to the
   designated data steward and system administrator. Do not delete anything until the
   partner instructs.
4. Notify the partner authorization owner, DPO/privacy reviewer, principal
   investigator, and data steward through the approved contact channel.
5. Record only observed facts, timestamps, data categories, roles notified, and
   containment actions. Do not speculate about cause or identify participants in a
   general incident log.
6. The partner authorization owner and DPO decide preservation, deletion, corrective
   action, and whether any future resumption may be considered. Require written
   direction and a new active authorization before resuming.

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
```
