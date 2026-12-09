# ProctorAI — Project Knowledge and Handover

The details below describe the previous seat-mapped release at `1c6e280`.
Today the Teacher Live Monitor opens a single classroom camera, displays
anonymous observations and keeps saved review alerts accessible. The website
needs no seat selection or camera calibration. See
[Classroom models](classroom-model-installation.md) for operating the new monitor.

**Purpose:** A practical, consolidated guide to the project, its architecture, completed work, operational limits, and remaining checks. This file is intended to help a new developer continue the project without relying on chat history.

- **Repository** `PROCTOR-AI-FYP/fypfall23`
- **Working branch at last handover** `main`
- **Last source revision inspected** `1c6e280`
- **Known hosted site** <https://fypfall23.vercel.app>
- **Known hosted API** <https://fypfall23-production.up.railway.app>

> Deployment and health were confirmed after revision `1c6e280` on 2026-10-06 (Pakistan time). Provider state can change; recheck GitHub deployment statuses and `/healthz` before relying on it. No secrets, private camera captures, or production account details belong in this document.

## What the project does

ProctorAI is a role-based exam monitoring and review platform. The current monitored-device flow uses a browser camera, locally runs head-pose estimation in a worker, and sends sampled images to the backend for phone/book recognition. Verified events are tied to a scheduled exam and assigned student seat. Alerts create review cases; people make the decisions in the case workflow. An automated signal is not a finding of misconduct and does not itself apply a penalty.

The current project includes a full institutional portal, CSV-assisted exam setup, role-scoped alerts and cases, evidence review, audit history, penalties and student appeals, plus separate AI-engine experiments and validation tools.

## Roles and workflow

| Role | Main responsibilities |
|---|---|
| Admin | Provision and disable staff/student accounts; manage classrooms and institutional detection policy; inspect audit history; import roster, classroom, schedule and assignment CSVs. |
| Exam Controller | Create and manage exam schedules; assign invigilators; import schedules and assignments; view session history/statistics. |
| Teacher / Invigilator | Start assigned exams; upload/resolve student seat assignments; monitor a student camera or use optional classroom mapping; receive and review alerts; confirm or dismiss alerts. |
| HOD | Review cases confirmed by teachers; decide case outcomes and penalties; review and decide student appeals. |
| Student | Sign in with the institutional account; view only their own case/penalty records; appeal an eligible decision; see appeal outcomes. |

Typical flow: Admin provisions users and rooms → Controller schedules an exam and assigns its teacher → students sign in and are linked to registration numbers → teacher uploads the exam seat CSV and starts the exam → teacher selects the monitored student seat and camera → verified event enters Live Alerts and the case workflow → teacher triages → HOD decides → student can appeal an eligible penalty.

Staff roles are provisioned by an Admin; Google sign-in does not let a person choose their own role. Students can be provisioned by the supported registration workflow. API authorization is enforced server-side and socket/evidence access is scoped to the permitted role, account, session, and invigilator/student relation.

## Architecture

```text
React 19 + TypeScript + Vite + Tailwind
  ├─ Supabase Auth client for Google OAuth / PKCE
  ├─ Same-origin REST calls and Socket.IO client
  ├─ browser head-pose worker (MediaPipe Face Landmarker)
  └─ Live monitor, setup, evidence and role-specific portals
            │
            ├── Local development: Vite :5173 → FastAPI :8000
            └── Hosted: Vercel rewrite → Railway FastAPI
                                      ├─ Supabase Postgres (asyncpg)
                                      ├─ Upstash Redis (rate limits, locks, pub/sub)
                                      ├─ Supabase private Storage (evidence)
                                      └─ optional HiveMQ Cloud integration (MQTT)
```

- **Frontend:** repository root, `src/`, built by Vite, deployed on Vercel.
- **Backend:** `backend/app/`, FastAPI, served as `app.main:asgi_app`; Railway builds `backend/Dockerfile`. It is configured as one always-on replica. The top-level `backend.py`/`backend/main.py` historic/demo paths are distinct from the hosted platform; use the README-selected ASGI app for the real role-based website.
- **AI code:** `ai-engine/` contains the Grounding DINO phone/book detector, MediaPipe head-pose implementation, experiments, recorded fixtures and validation tools. `backend/app/vision/` contains the backend adapters used by the platform.
- **Persistence:** schema and seed files are in `backend/db/`. Supabase Postgres is the system-of-record; private Storage buckets are `snapshots` and `evidence-clips`.
- **Live updates:** Socket.IO for authorized alert events and opaque change invalidations, with REST reconciliation when socket delivery is missed. The Vercel production rewrite uses polling; local Vite can use WebSocket with polling fallback.

## Sign-in and hosted routing

The browser performs Google OAuth through Supabase. Supabase returns to `/login?code=...`; the client exchanges the PKCE code, sends the access token to `POST /api/auth/session`, and the backend verifies it against Supabase, validates institutional eligibility, derives the existing/provisioned role, and sets an HTTP-only application session cookie. On refresh, `GET /api/auth/me` restores the session. The login code avoids briefly displaying a previous account portal during a new OAuth callback.

Vercel serves the frontend and forwards `/api/*` and `/socket.io/*` through `vercel.mjs` to Railway. Keep `VITE_API_BASE_URL` empty for the hosted site so the cookie remains first-party through that proxy. The frontend needs the public Supabase URL and anonymous key. Private DB, Redis, JWT, internal API, and Supabase service-role values belong only in Railway. Supabase Auth must allow the exact production and local `/login` redirect URLs; the Google OAuth provider's callback points to Supabase.

Local mode is intentionally separate: run the website and backend locally, configure local Supabase/backend settings, and use the local-only launcher. Cloud containers cannot access a classroom PC webcam; camera capture in hosted monitoring is from the browser device over HTTPS. Keep backend-local camera hardware disabled in Railway.

## AI and camera behavior

### Current monitored camera path

The default Teacher Live Monitor camera is the **DeviceCamera** path. It binds a camera run to the signed-in teacher, active exam, selected registered student, and current assignment. A teacher can select a student seat. The current default is one clearly visible student per camera view. The optional Classroom Mapping / RoomCamera path uses configured seat regions; its support depends on calibrated polygons and per-seat attribution. The seating plan is a mapping aid and CSV identity display; it does not make a single ordinary camera reliably identify an entire lecture hall.

The website captures the device camera with `getUserMedia`. Head pose runs in a browser worker to keep the preview moving. For an active exam, a server-side head check can validate/calibrate and persist an eligible sustained alert. Object checking sends a sampled JPEG to the backend Grounding DINO detector. Results are drawn over the preview when visual matching succeeds, and the UI separately shows **Latest object check** with the exact checked frame, returned boxes, confidence, and elapsed check time. This makes a successful model detection visible even if an object moves and the preview tracker loses the match.

Object requests use an authenticated job endpoint so an HTTP timeout does not discard a long CPU inference. The browser uploads a frame once and polls that job; the backend bounds active work, keeps one running inference from being starved by overlapping attempts, rechecks authorization on result retrieval, and revokes delivery when the camera stops or expires. Existing cleanup/commit boundaries are retained for uploaded evidence. Object preview matching/tracking is display-only and cannot create a case.

### Models and thresholds

- **Head pose:** MediaPipe Face Landmarker canonical-face transformation, neutral-relative rotations, calibration and timing checks. Yaw/pitch/roll axes have explicit conventions; sustained yaw and downward pitch can show warnings after thresholds and hold time. A physical test historically passed forward/side turns; downward webcam threshold was not conclusively established. A warning or pose alone is not proof of misconduct.
- **Objects:** Grounding DINO tiny, with phone and book prompts/classes enabled. Inference is server-side and CPU-bound on the hosted service. In the reviewed docs, recognition thresholds are phone `.50` and book `.60`; repeated qualifying observations are required over time before evidence/case creation. Scores are policy values, not probabilities of cheating. Administrator policy controls sensitivity/weights within the backend rules.
- The previous recorded QA achieved phone and book recognition, moved-box tracking and a saved review alert. Local recorded object inference was measured at roughly eight seconds in the latest integrated browser run. That is slower than frame-rate object detection. Browser camera/head preview remains independent. Do not describe this as full-frame-rate inference.
- The object job/overlay fix was committed in `637d76f`; the prior camera default restoration and immediate alert result delivery are in `4e63bdc` and earlier history.

### Evidence and review

Each saved detection is associated with a case and a private trigger-frame snapshot. Depending on the capture path and retention state, review media may be a snapshot, available video clip, or retained record image. Evidence APIs sign short-lived private Storage URLs and enforce reviewer access. The UI refreshes expired links and polls for media while a clip is pending; it displays the saved snapshot as soon as that URL is available. Evidence is surfaced in teacher alert review, HOD case review and appeal review, and teacher session-report case rows. A privacy blur control is available on case review.

The video clip pipeline compresses uploaded clips and stores a record image; clips can later be deleted under the retention policy while a record image remains. Not every browser camera detection creates a video clip: the current device camera may save a snapshot only. A clip-pending state therefore must not conceal a saved snapshot.

### Alert feed

Live Monitor's right panel is the primary teacher alert feed. Camera responses include committed, authorized detection rows for immediate display; socket events deliver alerts to assigned viewers; REST reconciliation recovers dropped socket/poll responses. The feed de-duplicates repeat delivery, keeps an alert across a partial/incomplete refresh, orders newer alerts first, and stays visible alongside the camera on desktop. On narrow layouts it precedes the seating plan. The same alert may also mark the matching assigned seat in the seating plan; the seat map is a second navigation view, not the only place alerts should appear.

## CSV setup and seat maps

The reusable setup kit and CSV templates are under `src/assets/setup-kit/`; the application also exposes setup downloads/generation. CSV Imports accepts:

- student roster
- classroom inventory
- exam schedule
- invigilator assignments

Admins can submit the full setup bundle; Exam Controllers can submit schedules/assignments for existing permitted setup. The importer previews and validates links/rows before a transactional commit; exact matches are skipped and invalid/conflicting batches are rejected. Existing roles/activation are not silently changed. Teachers still upload student-to-seat mappings for a session and can generate a seat plan. Actual camera-region polygons require room/camera setup; CSV identity assignment alone cannot derive camera geometry.

## Functional areas and important paths

| Area | Main source |
|---|---|
| Authentication, role routing, session | `src/lib/auth-context.tsx`, `src/lib/supabase.ts`, `backend/app/routers/auth.py` |
| Admin users, rooms, thresholds, audit | `src/pages/admin/`, `backend/app/routers/admin_*.py`, `classrooms.py` |
| Controller schedule and assignments | `src/pages/controller/`, `backend/app/routers/schedule.py` |
| CSV preview/commit | `src/pages/setup/CsvImports.tsx`, `backend/app/services/csv_imports.py`, `backend/app/routers/imports.py` |
| Teacher session/monitor/alerts/report | `src/pages/teacher/`, `src/components/monitoring/`, `backend/app/routers/device_camera.py`, `detections.py`, `sessions.py` |
| HOD case and appeal workflow | `src/pages/hod/`, `backend/app/routers/cases.py`, `appeals.py` |
| Student cases and appeals | `src/pages/student/`, `backend/app/routers/cases.py`, `appeals.py` |
| Evidence signing, upload and retention | `src/components/evidence/EvidenceViewer.tsx`, `backend/app/routers/media.py`, `backend/app/services/media.py`, `storage.py`, `retention.py` |
| Scoring/detection policy | `backend/app/services/detection.py`, `signal_policy.py`, `ai-engine/composite_scorer.py` |
| Realtime delivery and roles | `backend/app/sockets.py`, `src/lib/api.ts`, `src/lib/live-alert-feed.ts` |
| Head pose and object models | `ai-engine/head_pose_detector.py`, `grounding_detector.py`, `backend/app/vision/` |

## Running locally

Prerequisites and versions in the repository README: Node.js 24 and Python 3.14 on the tested Windows setup; access to configured PostgreSQL, Redis, and Supabase Auth/Storage. Install dependencies with `npm ci` and the relevant `ai-engine/requirements.txt` plus `backend/requirements.txt` into the local venv. Prepare the existing model assets with `ai-engine/prepare_models.py` as documented. Configure the ignored root `.env.local` and backend environment using `.env.example` files; never copy private values into Git or this handover.

Use `scripts/start-local.ps1` from the repository. The normal local full site is at `http://127.0.0.1:5173/`, with the local API on port 8000. Local camera support is enabled by that launcher. Sign in with the institutional Google account; on local auth setup, allowed redirects must include the chosen exact localhost/127.0.0.1 login URL.

For Teacher monitoring: open an active exam assigned to the teacher, upload/verify the session seat map, enter Live Monitor, select an assigned registered student seat, allow camera access, start camera and set neutral while facing forward in normal exam posture. Ensure another application is not holding the webcam. Stop the camera when finished.

## Tests and recorded verification

Commands from the project:

```powershell
npm ci
npm run build
npm run lint
npm run test:auth
npm run test:vision
npm run test:alerts
npm run test:deployment
```

The backend has a broad pytest integration suite. It must run only against the disposable test services provided by the project launcher/Docker profile; some fixtures truncate tables. **Do not run raw backend pytest against the configured local/production environment.** The isolated launcher is `backend/scripts/test_local_platform.py`; verify its fixture configuration before use. The October 2026 work used disposable Postgres/Redis and recorded-camera fixtures, not production data.

Recorded browser QA previously verified the real model code using isolated fixture users/database and a recorded camera image: phone/book detections, saved alert/case, HOD access, preview moving-box behavior, head tracking continuing during slow object checks, feed visibility, plus evidence views and responsive feed layout. It did not verify a human's physical webcam on the hosted site or inspect Railway production logs. Treat the recorded test as a regression check, not physical-device acceptance.

The last evidence/feed work was verified with a successful frontend build; 46 targeted frontend tests; 15 backend evidence tests; and isolated browser checks for right-panel delivery, incomplete REST refresh, REST fallback, desktop/mobile layout, teacher snapshot review, delayed evidence polling, HOD review, session reports, and appeal review. A source comparison confirmed the hosted browser head-pose worker matched the repository copy at that time. The hosted deployment status and `/healthz` were successful after revision `1c6e280` in the earlier session.

## Completed work recorded so far

- Built and connected a five-role institutional React/FastAPI platform, authentication, authorization, schedules, cases, penalties, appeals, notifications and audit trail.
- Added reusable CSV setup templates, preview and transactional imports for roster, classrooms, exams, and assignments; added seat-map templates/generator and session seat assignment.
- Integrated browser-device camera head pose and server object checks with the role/session/seat-bound case workflow; added background object jobs, retry handling, visible checked-frame results, and bounded preview tracking.
- Fixed real-time alert display/delivery paths through committed camera responses, socket events and authorized REST refresh. Added alert feed UI layout changes and protection against stale/partial snapshots erasing committed alerts.
- Fixed the evidence viewer/API to make saved snapshots visible while clip processing is pending; added background media refresh and evidence entry points for teacher alert review, HOD cases and appeals, and teacher session reports.
- Improved privacy and access boundaries: secure session cookies, CSRF, API authorization, private signed evidence, no camera upload to source control, and role-filtered socket delivery.
- Restored the existing landing page after an attempted redesign at the user's request. A university panel PPTX was created and later had private camera backgrounds cropped; that deliverable is separate from the app source.
- Hosted the Vite site on Vercel and FastAPI API on Railway; repository `main` is configured for provider deployments. The last commits recorded here are `637d76f` (object checks/overlays) and `1c6e280` (evidence and Live Alerts). Earlier Git history contains the backend/frontend platform and head-pose work.

## Known remaining work / limits

These are the known open items or acceptance boundaries from project docs and work history. Recheck current code/provider state before treating them as active defects:

1. **Physical hosted camera acceptance:** after deploy, a real Teacher account should restart the camera and confirm a known test phone/book produces a checked-frame result, and a teacher-approved head turn generates the expected warning/alert. Recorded fixture tests cannot replace this. Do not create fake exam alerts for a production test.
2. **Head-pose downward physical check:** the historical physical webcam run did not conclusively sustain the downward pitch threshold. Synthetic geometry/timing tests passed; repeat a consented human-device test if this acceptance point matters.
3. **Object latency/capacity:** hosted CPU inference is measured in seconds (roughly eight seconds in one recorded browser run), not real-time frame-rate recognition. One model job at a time is bounded; simultaneous camera demand queues via retry/no backlog. Capacity/performance improvement would require separately scoped infrastructure/model work and must preserve the currently accepted model behavior.
4. **Whole-class monitoring:** default tested monitor is one selected student per camera. Automatic reliable whole-room student detection/identity association requires validated camera coverage, calibration, and separate attribution engineering. CSV seats alone do not solve this.
5. **Room mapping operations:** classroom polygon definitions must correspond to real camera perspective and room seating. Confirm per-seat mapped results against an actual configured room before relying on classroom mode.
6. **Production observability:** previous hosted tests did not access Railway logs because provider login was unavailable. Review logs and configured Supabase Storage permissions/retention through the account owner when available.
7. **Service dependencies:** test that Supabase auth redirects, Storage buckets, DB/RLS, Upstash TLS, and provider environment settings remain correct after account/config changes. A healthy `/healthz` proves process health, not that Google auth and each external integration works.
8. **Feature scope:** lip movement/gaze and physical room camera hardware exist as enum/demo/model exploration but are not part of the current live browser detection acceptance. Current enabled object scope is phone and book.
9. **Routine release validation:** rerun the relevant focused build/test suites after future changes; never seed or destructively test against a real production database. Confirm both Vercel and Railway deployment statuses for the exact pushed commit.

## Data, privacy, and security notes

- Environment files and credentials are git-ignored. `.env`, `.env.local`, `backend/.env`, service-role keys, JWT/internal secrets, database and Redis URLs must not be pasted into this document, GitHub, a frontend variable, or browser logs.
- Browser camera permission is explicit. The monitor must be tied to the active session/teacher/seat; a private camera snapshot is only reviewable through an authenticated API/signed URL.
- Raw recorded QA images, model checkpoints, model caches, and local evidence live in ignored runtime/validation folders; do not add them to commits.
- The app stores alert/case/evidence metadata and uses a human decision workflow. Scores communicate policy signal strength and are not a guilt probability.
- Production `/healthz` is intentionally a minimal service-health check. Use authenticated, non-destructive checks to test workflows.

## Useful documents

- `README.md` — top-level setup, deployment, auth, and architecture instructions.
- `backend/README.md` — managed-service provisioning and backend operations.
- `backend/LOCAL_PLATFORM.md` — local workflow, roles, recorded acceptance and test safety.
- `docs/room-monitoring-and-scoring.md` — camera modes, score semantics, room mapping, and alert/evidence behavior.
- `ai-engine/README.md` — AI experiments and commands.
- `ai-engine/HEAD_POSE_VALIDATION.md` — head pose geometry, calibration, thresholds and historical physical validation.
- `ai-engine/HEAD_POSE_NOTEBOOK_REVIEW.md` — review of the supplied notebook comparison.
- `docs/design-tokens.md` — frontend design tokens.
- `src/assets/setup-kit/SETUP_GUIDE.md` — CSV and seating setup kit guide.

---

This document is a handover snapshot, not a substitute for checking the current branch, provider dashboards, environment variables, and live user workflows before a release.
