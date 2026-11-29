# Face-login proof-of-concept direction

The partner's current direction is to pursue face recognition as much as possible
for this capstone prototype. This is not authorization to collect participant data
or to enable face login in a live build.

## Provisional scope

- Face login may be evaluated for non-administrator roles.
- An administrator may use face login only together with the existing password
  check; face recognition alone must not grant an administrator session.
- Password fallback remains available for every role.
- WebAuthn remains a disabled spike. A WebAuthn assertion can report user
  verification, but it cannot prove that a face rather than a PIN or another
  platform method was used.
- Real-photo evaluation and real-face camera testing wait for written participant
  consent and review by the partner's Data Protection Officer (DPO).

## Decisions still needed from the partner

1. Is a face-derived template database held by the application acceptable, or must
   templates remain exclusively with the platform authenticator?
2. Who owns participant consent and the privacy notice, and who obtains the DPO's
   legal and Data Privacy Act review?
3. Which Windows devices and versions will be available, and which have
   infrared-capable cameras?
4. May administrator accounts use face login only with a password, or should
   administrators be excluded entirely?
5. What is the decision and review timeline, including the dates for device
   confirmation, consent approval, and DPO review?

Until those questions are answered in writing, the face line remains a
generated-data technical investigation only. Face login stays disabled, no
threshold is selected or changed, and no real-photo or real-face test is run.
