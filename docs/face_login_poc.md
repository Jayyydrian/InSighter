# Face-login proof of concept

## Contract A: server-side verification

The client submits bounded image frames and a one-time challenge nonce. It never
submits an embedding, similarity score, threshold, model identifier, or match
decision. The backend binds each challenge to the current session and claimed
username, expires it after 60 seconds, and consumes it atomically on the first
verification request.

All mutating routes require the normal CSRF header. `POST /api/face/challenge`
accepts `{"username": "..."}` and returns a nonce with its prompt sequence;
`POST /api/face/login` accepts `username`, `nonce`, `sequence`, and `frames`,
where each frame has exactly
`content_type` (`image/jpeg` or `image/png`) and base64 `data`.
Authenticated enrollment uses `POST /api/face/enroll` with `frames`,
`consent: true`, and the current password for step-up verification. The same
consent and password check is required to replace an existing template.
`DELETE /api/face/template` requires the current password and removes only the
authenticated caller's template.

The backend decodes frames in memory, runs a minimum frame-variation check,
then verifies a server-selected, nonce-bound sequence of head-turn prompts from
the detector's five landmarks before comparing embeddings against only the
claimed active user's encrypted template. The frame-variation check (not spoof
protection) and prompted head-turn check are demo-grade. Failed checks and failed matches
count as face-login failures; a request where no face is detected is audited
but does not count toward face lockout. Responses disclose only authentication
success or generic failure. Audit details use fixed categories only; no scores,
embeddings, passwords, or image data are logged.

The challenge returns three independently randomized left/right (relative to
the preview) prompts, with replacement, giving eight possible sequences. Pitch
prompts are not used because the current five landmarks do not support reliable
pitch estimation. The client captures one frame for each prompted turn followed
by a forward-facing frame and submits the sequence with the nonce. The backend
stores the three prompts with the one-time challenge and checks the submitted
sequence against that stored value before inference.

Requests accept 3 to 5 JPEG or PNG frames, at most 512 KiB per frame and 4 MiB per
request. PNG IHDR and JPEG SOF dimensions are validated before OpenCV is loaded
or decoding begins; the maximum is 1280 x 1280 pixels, with OpenCV's image
pixel limit set to the same bound. Frames are cleared from application
references after use and are never written to disk, audit records, or database
rows. Templates can be created only through password-verified, explicitly
consented enrollment; admin accounts are excluded from enrollment and face
login.

Challenge issuance is limited to 10 requests per IP per minute and 60 requests
per minute process-wide. Face verification and enrollment are limited to 5
inference attempts per IP per minute and 10 attempts per minute across all
clients sharing the configured database. Face failures use a throttle namespace
separate from password login: three failures within 15 minutes lock face login
for 60 seconds, with the delay increasing exponentially to a one-hour cap.
Password failures keep their existing independent three-attempt policy.
The per-IP verification limit is checked first, then the one-time nonce is
consumed, and only then is the database-global inference budget charged.

All face routes return 404 while `INSIGHTER_FACE_LOGIN` is disabled. For
structurally valid requests with a consumed challenge, login runs the
frame-variation and prompted head-turn checks,
face-detection, alignment, and embedding work before deciding whether the
claimed account is unknown, inactive, administrative, locked, or eligible.
The computed result is discarded for rejected accounts. A configurable minimum
duration (`INSIGHTER_FACE_MIN_LOGIN_SECONDS`, default 0.25 seconds, maximum 2
seconds) remains as an additional floor. The evaluator's generated-frame timing
uses the real CPU recognizers, but not the Flask route or database; it cannot
establish end-to-end timing equivalence. Password and face login share the same
username normalization: trim whitespace and compare Unicode `casefold()`
values, including accounts whose stored usernames have mixed case.

The face-specific database tables are created only when
`INSIGHTER_FACE_LOGIN=1`; the encrypted template table is also guarded against
creation while the feature is disabled. The recognizer loads only when a face
route is first used. Set
`INSIGHTER_FACE_LOGIN=1`, `INSIGHTER_FACE_KEY`, `INSIGHTER_FACE_MODEL_ROOT`,
and a calibrated `INSIGHTER_FACE_THRESHOLD` to enable it. Missing optional
packages, model assets, or runtime configuration make face routes report
unavailable; password login remains available. Do not select a threshold
without model/provider-specific calibration. No `INSIGHTER_FACE_THRESHOLD` is
recommended by this evaluation. A production candidate requires a substantially
larger calibration set, enough independent impostor observations to resolve the
target FAR, and comparison with each model's published ROC under a comparable
protocol.

The maintenance utility `python scripts/face_templates.py --db <path> count`
prints only the template count. To remove templates, use
`python scripts/face_templates.py --db <path> purge --all` or
`python scripts/face_templates.py --db <path> purge --user <username>`.
`INSIGHTER_DB_PATH` may replace `--db`. Purges create a SQLite-backup-API
snapshot first and write one category/count audit entry. The repository's
`database.db` requires the explicit `--confirm-default-db` flag. Run this
utility only against an intended database and protect its backup like the
original.

The desktop login and face-template dialog accept an injected camera provider.
`desktop_app.face_camera.FakeCamera` supplies synthetic UI and contract-test
frames. The optional OpenCV camera provider is constructed only after a user
clicks the face-sign-in button or enrollment button and opens the camera only
during capture. It requests 640x480 capture, discards the first three frames,
resizes larger input to at most 640x480, and JPEG-encodes at quality 90,
reducing dimensions further if needed to respect the 512 KiB per-frame limit.
The backend continues to accept PNG and JPEG frames. Five base64 frames must fit
within the 4 MiB request limit.

A daemon Python thread performs camera open/read and encoding. Qt receives JPEG
preview data through signals, copies it into an owned `QImage`, and displays it
at a maximum of approximately 15 frames per second; no OpenCV GUI window is
created. The camera index defaults to 0 and can be set with
`INSIGHTER_CAMERA_INDEX`. The preview shows a visible camera-on state and has a
10-second open timeout. Frames remain in memory and are not written to disk.
Enrollment captures four frames (forward, left turn, right turn, forward); the
backend averages all four embeddings for the template. OpenCV remains an
optional dependency.

The capture worker is daemonized and is never joined by the UI. Normal
cancellation sets the cancellation flag; the worker exits its read loop and
releases the device on that same worker thread. If a read is still in progress
after the named `CAMERA_RELEASE_GRACE_SECONDS` grace period (default 2
seconds), a separate daemon release thread makes a best-effort release attempt
so a stuck driver cannot block process exit. Calling a device release method
concurrently with a stuck read is driver-dependent and may be unsafe; this
fallback is deliberately limited to reads that remain marked in progress.
While `VideoCapture` is opening, cancellation is recorded; if open has not
returned there is no handle to release, so that daemon operation is abandoned
and cannot prevent process exit. After the 10-second open timeout the dialog
and application continue/exit without waiting. A driver that ignores release
may retain the device until its call returns or the process exits.

### Manual camera checks (Phase 4)

Run these checks only on a disposable demo account and backend:

1. Select the OBS virtual camera at index 0 and confirm the preview is from
   that device; if another device is selected, set `INSIGHTER_CAMERA_INDEX`
   and repeat.
2. Click **Sign In with Face**, wait for the visible camera-on state, follow
   each prompt, and confirm the capture button advances through all frames
   before verification starts.
3. Cancel after the camera-on state and confirm capture stops, the camera
   indicator light turns off, and password sign-in remains available.
4. Start capture while the camera driver is slow to open, then close the
   dialog/application. Confirm shutdown is not blocked; repeat with a driver
   that remains stuck at exit and note that device-release behavior is
   best-effort and driver-specific.

This is a local demo, not production authentication. The frame-variation and
head-turn check is demo-grade; it does not stop live deepfakes or injected
virtual cameras. A rotated printed photo may satisfy the landmark-based turn
check. Any local client can lock a named user's face login or exhaust
the global inference budget. User-facing template deletion is unavailable
while the feature flag is off; use `scripts/face_templates.py` against the
intended database. The backend shares a machine with its desktop client, so
privileged admin accounts stay excluded. Unit tests use injected fake
recognizers and synthetic vectors. Real-photo work must be run only by the
owner from a locked external folder.

## Stage 2 evaluation (owner-run only)

The evaluation runner is `scripts/face_eval.py`. It requires an external model
root in `INSIGHTER_FACE_MODEL_ROOT`, reads images from one immediate child
directory per person, runs both `buffalo_l` (reference) and `auraface_yunet`
on CPU, and writes one aggregate JSON result to `--out`. Use a locked output
folder; `--out` is required and the result path must be outside the repository,
input directory, and drive root. The runner blocks `socket.socket`, `socket.getaddrinfo`, and
`socket.create_connection`, and sets offline flags for model and telemetry
libraries. Tests assert connection attempts fail loudly.

The runner reads source image bytes into memory and decodes them with
`cv2.imdecode`; it does not call `cv2.imread`. It keeps decoded frames,
landmarks, and embeddings in process memory only. It writes no embeddings,
crops, caches, thumbnails, temporary image files, or debug images. Its result
contains aggregate counts, score distributions, held-out FAR/FRR with Wilson
95% confidence intervals, threshold-resolution status, model timing, peak
memory, template-strategy comparisons, error-category counts, and
statistical-power notes. EER is accompanied by its pair counts and a warning
when there are fewer than 30 genuine pairs; it must not be treated as an
accuracy headline at that sample size. It never outputs image
filenames, directory names, participant codes, paths, or exception messages.
Warnings and library logs are suppressed during a run.

### Input layout and image preparation

The `--data` folder must contain one immediate subfolder per person, with at
least six photos in each folder. Put only that person's still photos there;
the evaluator does not use a filename prefix or ordering to label poses.
Instead, it estimates yaw from the detector's five landmarks: the lowest
absolute yaw is treated as frontal, and landmark displacement distinguishes
left- and right-turned images. The accepted extensions are `.jpg`, `.jpeg`,
and `.png`; nested folders, symlinks, and other file types make the layout
invalid.

Every image is decoded from bytes, resized to fit within 640x480 while
preserving aspect ratio, encoded in memory as JPEG quality 90, decoded again,
then sent to recognition. The shared production encoder further reduces a
frame if needed to stay under the backend's per-frame byte limit. This
approximates the production webcam image path.
OpenCV's color decoder applies supported EXIF orientation metadata before the
resize. HEIC/HEIF is not supported: convert it to JPEG before running. The
input limit is 25 MiB and 20 megapixels per source image; downscale larger
phone images before use if they exceed either limit.

Run `--check-layout` first. It prints only the number of people and the
minimum, median, and maximum photos per person (plus an aggregate layout-error
count); it never prints folder or file names. Use `--min-people 2` for a
small, pilot-safe run. At least two people are needed to form impostor pairs;
this is not enough for a production FAR claim.

For owner-supplied consented subgroup analysis, `--groups <external-json>`
accepts a JSON object mapping every participant subdirectory name to a
category label, for example `{"person-folder":"consented-category"}`. The
mapping is read only in memory; the result includes category-level aggregates
but never the mapping keys. Supply category labels only, not names or P-codes.
Group FAR/FRR uses the same global calibration-only threshold as the overall
held-out report.

For each participant, identical image bytes are deduplicated and unique images
are ordered by SHA-256. The first `max(5, min(n-1, floor(0.8*n)))` unique images
form calibration; the remainder are held out. Duplicate bytes always remain
in one split, and runtime checks reject any overlap between template source
photos and probe photos. Averaged templates use four calibration embeddings
with the lowest absolute landmark yaw proxy; single-frontal templates use the
lowest-yaw calibration image. Probes come only from the held-out split. The
JSON reports allocation counts and rules, never photo identifiers. When there
are at most ten participants, leave-one-person-out thresholds are also
reported.

The evaluator reports the smallest empirical FAR resolution as `1/n`, where
`n` is the calibration impostor-pair count. If the requested FAR of 1e-3 is
below that resolution, it reports `threshold not resolvable at this sample
size` and emits no threshold. FAR/FRR intervals use Wilson 95% binomial
intervals; pair dependence means those intervals can still overstate
confidence. EER is shown only alongside counts and a warning below 30 genuine
pairs.

The input must contain at least six unique supported `.jpg`, `.jpeg`, or `.png`
images per person for the fixed split and calibration threshold. Set the model-root
environment variable to the external model folder and use an output file
inside a locked folder, not at a drive root. If groupings are supplied, add
`--groups <external-group-map.json>`; the map must also be stored outside the
repository and input directory.

The threshold report includes the number of held-out impostor pairs at or
above its threshold and the highest calibration and held-out impostor scores.
Detector recall includes a Wilson 95% binomial interval. The comparator uses
different detectors on a small sample; recall differences are descriptive and
do not establish superiority.

Do not set or recommend `INSIGHTER_FACE_THRESHOLD` from a pilot or this
evaluation. Calibration needs a substantially larger impostor set, and each
model's candidate threshold must be compared with its published ROC using a
comparable population and protocol. A threshold meeting a nominal empirical
FAR at this small sample size is not a safety claim.

The observed genuine-score medians differed between four-frame averaging and
single-frontal templates, but the available sample cannot measure a reliable
effect on FAR or FRR. It does not support a claim that averaging significantly
improves verification.

The rule-of-three upper bound (`3/N`) is reported when there are zero observed
false accepts, where `N` is the held-out impostor-pair count. Pair observations
share participants and images and therefore are not independent; effective
statistical power is substantially lower than the pair count suggests. Small
samples can support descriptive score distributions and observed sample
rates, but cannot establish production FAR, stable FAR=1e-3, or demographic
fairness. A small or imbalanced participant group is not sufficient evidence
for a fairness conclusion.

Generated no-face frames stop at detection; they do not measure full account
outcome paths or justify a minimum-login floor. The evaluator randomizes at
least 30 detector-only samples for each simulated outcome label after warm-up,
then collects separate 30-sample alignment-only and embedding-only timings on
generated inputs. These are isolated stage timings, not end-to-end account
timings. The evaluation leaves the floor recommendation unset. A floor
recommendation must wait for an owner-run real-face test; full-route timing
must account for user-visible delay and tails.

The Flask application caches its AuraFace+YuNet recognizer in a process-global
`_face_recognizer` guarded by a lock. It is loaded on first face-route use,
then reused across requests; it is not reconstructed per request. The
evaluator reports each model's load time and per-frame detection, alignment,
and embedding latency. An in-process Flask test-client check can exercise
enrollment, challenge, match, wrong-user, no-face, and rejection paths.
Generated no-face inputs can exercise challenge issuance and generic failure
handling, but successful enrollment, matching, and post-face rejection paths
require real face images. The desktop camera dialog and live head-turn
challenge require a physical or virtual camera and are not exercised by a
still-image test.

The earlier camera byte-budget measurements are not interchangeable: a noisy
640x480 JPEG was 276,166 bytes before Base64, while 789,022 bytes was a compact
JSON request containing five different JPEG frames (noise and gradients at
multiple resolutions) after Base64 growth and JSON overhead. The latter was
below the 4 MiB `MAX_FACE_REQUEST_BYTES` request limit.

The manually obtained model files used by this PoC are:

| File | Licence / use | Source | SHA-256 |
|---|---|---|---|
| `1k3d68.onnx` | InsightFace buffalo_l pretrained weights; non-commercial research use accepted for this PoC | [buffalo_l release archive](https://github.com/deepinsight/insightface/releases/download/model-zoo/buffalo_l.zip) | `df5c06b8a0c12e422b2ed8947b8869faa4105387f199c477af038aa01f9a45cc` |
| `2d106det.onnx` | InsightFace buffalo_l pretrained weights; non-commercial research use accepted for this PoC | [buffalo_l release archive](https://github.com/deepinsight/insightface/releases/download/model-zoo/buffalo_l.zip) | `f001b856447c413801ef5c42091ed0cd516fcd21f2d6b79635b1e733a7109dbf` |
| `det_10g.onnx` | InsightFace buffalo_l pretrained weights; non-commercial research use accepted for this PoC | [buffalo_l release archive](https://github.com/deepinsight/insightface/releases/download/model-zoo/buffalo_l.zip) | `5838f7fe053675b1c7a08b633df49e7af5495cee0493c7dcf6697200b85b5b91` |
| `genderage.onnx` | InsightFace buffalo_l pretrained weights; non-commercial research use accepted for this PoC; not loaded by the face adapter | [buffalo_l release archive](https://github.com/deepinsight/insightface/releases/download/model-zoo/buffalo_l.zip) | `4fde69b1c810857b88c64a335084f1c3fe8f01246c9a191b48c7bb756d6652fb` |
| `w600k_r50.onnx` | InsightFace buffalo_l pretrained weights; non-commercial research use accepted for this PoC | [buffalo_l release archive](https://github.com/deepinsight/insightface/releases/download/model-zoo/buffalo_l.zip) | `4c06341c33c2ca1f86781dab0e829f88ad5b64be9fba56e56bc9ebdefc619e43` |
| `glintr100.onnx` | AuraFace-v1; Apache-2.0 accepted for this PoC | [AuraFace-v1 pinned file](https://huggingface.co/fal/AuraFace-v1/blob/af6d057c9b0ec4071d4c49c80e3539258798b609/glintr100.onnx) | `a7933ea5330113b01c9b60351d8f4c33003f145d8470ac5f0e52ee2effe25c60` |
| `face_detection_yunet_2026may.onnx` | YuNet; MIT accepted for this PoC | [OpenCV Zoo pinned file](https://github.com/opencv/opencv_zoo/blob/48b10fa505aeb51fbd127fc60a5c660040e823b7/models/face_detection_yunet/face_detection_yunet_2026may.onnx) | `ebafce4e3c118d6554634be5c27ab333b4c047a9a8c3faf1d7cf93101c22f0f0` |

### Dependency audit and lock plan

`requirements-face.lock.txt` is generated with the already available `uv`
using `uv pip compile --no-deps --generate-hashes --python-version 3.11`.
It pins and hashes the 24 explicit packages from `requirements-face.txt`;
`--no-deps` is intentional because InsightFace declares GUI `opencv-python`,
while the approved environment uses only `opencv-python-headless`. Install
with `pip install --no-deps --require-hashes -r requirements-face.lock.txt`.
The generated lock does not include GUI OpenCV.

The first `pip-audit -r requirements-face.lock.txt` attempt let pip resolve
InsightFace's undeclared-in-this-headless-lock GUI OpenCV dependency and
failed hash-mode validation. The explicit, hash-pinned set was then audited
without dependency resolution using
`uvx --from pip-audit pip-audit -r requirements-face.lock.txt --no-deps --disable-pip`;
the advisory service returned “No known vulnerabilities found.” This audits
the 24 pinned packages in the CPU manifest, not packages outside that
manifest. `uvx` created a temporary audit-tool environment and cached its
tool dependencies; it did not modify the project or face runtime environments.
Repeat the audit before release with an approved current advisory service. Do
not hand-author wheel hashes.

### Data deletion plan

After the owner has reviewed and retained only the aggregate results they
intend to keep, delete the original participant-photo directory and any
copies, exports, backups, or temporary generated-input directories. Delete
the aggregate result file and any additional derived material created outside
the runner (including notebooks, screenshots, logs, and reports) unless
retention is explicitly authorized. The runner itself creates no temporary
biometric artifacts. Keep the source photos on an encrypted volume while
needed; ordinary file deletion on SSDs may not securely erase old blocks, so
use the storage owner's approved encryption-key destruction or secure-media
procedure. Do not put photos or derived biometric artifacts in the repository,
commits, chat, logs, or shared cloud storage.

### GPU plan (not installed; verified 2026-11-03)

Keep the CPU environment unchanged. PyPI lists
`onnxruntime-gpu==1.30.0`'s CPython 3.11 Windows x64 wheel at 160,469,661
bytes (about 153 MiB), uploaded 2026-09-10. ONNX Runtime's current CUDA
provider table says 1.30.x uses CUDA 13.0 and cuDNN 9.x; CUDA 13.0-built
packages require CUDA 13.0 or newer. NVIDIA's current support matrix lists
cuDNN 9.27.0 with CUDA 13.0 through 13.4.

The optional PyPI CUDA 13 component wheels currently report these Windows
sizes: NVRTC 13.4.92, 46,972,283 bytes; CUDA runtime 13.4.92, 2,778,543;
cuFFT 12.4.0.43, 160,953,139; cuRAND 10.4.4.72, 56,731,059; nvJitLink
13.4.92, 39,053,950; and cuDNN 9.27.0.42, 436,469,905. However,
`nvidia-cudnn-cu13` depends on `nvidia-cublas`, and the current PyPI
`nvidia-cublas` release has no Windows wheel. Therefore do not rely on the
PyPI `cuda,cudnn` extras as a complete Windows install plan. Before any
separate approval, verify an official NVIDIA Windows CUDA/cuDNN distribution,
its exact download and extracted sizes, driver/GPU compatibility, and hashes;
the NVIDIA support matrix does not provide a single install size.

If approved, use a second external Python 3.11 venv, a matching NVIDIA driver,
and vendor CUDA/cuDNN files extracted under a separate external directory.
Keep DLL paths process-scoped and leave both the project and CPU environments
unchanged. Risks include unsupported driver/GPU combinations, CUDA/cuDNN DLL
collisions, ABI mismatch, and a large disk footprint. Undo by restoring the
process environment and deleting only that GPU venv and extracted directory;
driver changes would require their own approval and rollback plan.

Sources: [PyPI ONNX Runtime GPU 1.30.0](https://pypi.org/project/onnxruntime-gpu/1.30.0/),
[ONNX Runtime CUDA provider requirements](https://onnxruntime.ai/docs/execution-providers/CUDA-ExecutionProvider.html#requirements),
and [NVIDIA cuDNN support matrix](https://docs.nvidia.com/deeplearning/cudnn/backend/latest/reference/support-matrix.html).

## Contract B: production alternative (registration foundation only)

For production, Contract B (Windows Hello/WebAuthn) is the intended path. A
development-only WebAuthn registration foundation now supports platform
authenticator credential creation, listing, and revocation when explicitly
enabled. It does not implement WebAuthn authentication, passwordless login,
the browser-to-desktop handoff, or production deployment configuration.
Registration work does not change the status of the custom face-login POC:
neither it nor the registration foundation establishes production readiness.
See [WebAuthn registration](./webauthn_registration.md) for its scope and
limitations.
## Partner direction and approval status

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
