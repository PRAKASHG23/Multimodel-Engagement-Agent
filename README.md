# Multimodal Attendance & Engagement Agent

Local Python and Streamlit application for reviewed attendance and anonymous classroom activity trends. It uses OpenCV, SQLite and deterministic rules. No AI account or paid API is required. This is a prototype, not a validated measure of mental attention, learning, emotion or achievement. Never use activity signals to grade or rank students.

## What the project solves

Instructors need to correct attendance without turning room-level activity measurements into individual assessments. One local session produces a reviewed named register and a separate anonymous report. A shared session ID lets the instructor select the same lesson in both views without labeling anonymous tracks with student names.

## Repository map

- `attendance_agent/`: OpenCV detection and tracking, audio processing, scoring, SQLite registry, access control and recovery.
- `dashboard/` and `streamlit_app.py`: Streamlit pages and entry point. `launch.py` checks the local runtime before starting the app.
- `tests/` and `scripts/`: regression tests, feature verification and synthetic stress tools.
- `.github/workflows/`, `.streamlit/` and `.vscode/`: CI, dashboard defaults and editor configuration.
- `verification_output/`: selected audit evidence. Historical archives and generated sessions stay local.

## Verification status

The [local verification report](verification_output/FINAL_VERIFICATION_REPORT.md) records the latest local regression results. The current access-mode change passed 121 tests with 1 skipped on the configured Python 3.12 environment; historic coverage and cross-platform CI figures are separately identified in the report. A separate process-level network denial run passed 101 tests. These are local results, not GitHub Actions results. The broader audit verified 178 of 195 applicable checks (91.3%).

The dashboard tests used mock devices. Real camera registration, microphone input, recognition accuracy, classroom timing and drift still need supervised validation. Linux and Windows jobs are configured but require results for the published revision. Use synthetic demonstrations only until the classroom checks and institutional privacy review are complete.

## Install and launch

The canonical runtime is `.venv-local` at the checkout root. The original `.venv` has unresolved dependency conflicts; do not use it. VS Code defaults to the project-local environment. If it cached an older selection, use **Python: Select Interpreter** and choose the Python executable in `.venv-local`. The dashboard task targets that environment directly.

Use CPython 3.11 (Linux CI target) or 3.12 (tested locally). The NumPy 1.x constraint is not intended for Python 3.13. Use **one** OpenCV distribution: the pinned headless contrib wheel includes LBPH. Do not install GUI OpenCV alongside it.

macOS/Linux, from the checkout:

```sh
python3.12 -m venv .venv-local
source .venv-local/bin/activate
python -m pip install -r requirements.txt coverage
python -m pip check
python launch.py --check
python launch.py
```

`python launch.py` starts the original dashboard directly in **trusted-local demonstration mode** on `127.0.0.1`. It does not require instructor setup or student sign-in. Demo records are stored in the isolated, ignored `.local-demo-data/` directory; this mode must use only synthetic/disposable records and must never be exposed on a network or used to access real student records. Remove that directory when finished if its demo data is no longer needed. Existing `output/` data is not read or modified in this mode. To run the credential-protected backend instead, set `ATTENDANCE_MODE=protected` before `python launch.py` and use a separately provisioned protected `ATTENDANCE_DATA_DIR`.

Windows PowerShell: use `py -3.12 -m venv .venv-local`, then `.\.venv-local\Scripts\Activate.ps1` and the same python commands. Linux: install ffmpeg, libsndfile1 and libportaudio2 with your package manager. On macOS use Homebrew ffmpeg, libsndfile and portaudio if needed. On Windows use an FFmpeg executable on PATH. The analyzer falls back to imageio-ffmpeg's bundled executable. The muxed-video pytest fixture specifically checks PATH; make FFmpeg available there to run it. SoundDevice needs PortAudio and OS permission; microphone is optional. Python packages require network access for initial installation, not classroom inference.

### Private local setup

For protected real-record use, choose a private directory on an encrypted disk (FileVault, BitLocker or LUKS). Set ATTENDANCE_DATA_DIR in the host environment; default is ./output. Ensure only the host account can read it. Use a fresh directory for evaluation. Do not point a trial at a production database. The default launcher mode is demo; select protected mode explicitly with `ATTENDANCE_MODE=protected`.

For protected-mode biometric enrollment or encrypted backups, generate **one** Fernet key in a private terminal; store it in an OS secret manager. Inject its value as ATTENDANCE_TEMPLATE_KEY whenever starting this installation. Do not regenerate per launch, paste it into chat, commit it or store it with the database. Local demonstration mode creates and reuses a separate, permission-restricted key in `.local-demo-data/`; this key and any demo face templates are disposable and must not be used for real records. For a disposable protected-mode POSIX test session only:

```sh
export ATTENDANCE_MODE=protected
export ATTENDANCE_DATA_DIR="$(mktemp -d)"
export ATTENDANCE_TEMPLATE_KEY="$(python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
python -m attendance_agent.admin init
python -m streamlit run streamlit_app.py --server.address 127.0.0.1
```

For persistent use supply the same protected directory and secret each time instead of the two temporary exports. Manual-only operation does not require a template key. Initialize once from the trusted host terminal. No web bootstrap or default password. Existing instructors sign in without reinitialization. Sign out before leaving. Login uses salted scrypt, five failures per account per five minutes and an eight-hour session limit. The host operator and anyone with direct file or Python access are trusted, not sandboxed by dashboard roles.

## Instructor and student workflow

1. **Student registry:** check identity and permission. Choose Manual only, camera photo or upload. Face enrollment requires explicit permission and exactly one detectable face. Protected mode supports provisioning student credentials only after independently verifying ownership; accounts require at least 12 characters. Demo mode uses disposable local records and has no student login flow. Reopen the page after enrollment to refresh the directory.
2. **Manual alternative:** Attendance → Manual attendance → Create manual register. All rows start unverified. Select the history entry, student, decision and reason. Save each reviewed decision. This does not invent observed seconds. Use the same controls to correct a live record; the audit retains the previous decision, verification state, reason, instructor and time. Named exports follow the history selection, status filter and search. Anonymous visibility is separate.
3. **Live camera sessions:** obtain permission from everyone in view for capture and face matching. If any person declines, use manual attendance without camera. Choose duration and threshold, confirm permission and optionally authorize the microphone. Start camera attendance opens one host camera. Confirm or correct each candidate before time accrues. Stop Attendance or wait for expiry. Keep the tab active; a missing UI heartbeat for over 30 seconds requests shutdown on the next sampled frame. A driver blocked in native read may need OS intervention.
4. **Review:** completed reports are selected automatically on rerun. Check verified totals and unverified rows before any decision. Anonymous track P1 is not student 1. The aggregate JSON, activity timeline, room audio, visible counts, components, suggestions and anonymous summaries come from the selected report. The default demo is synthetic. Older timestamp folders without provenance are labeled unknown.
5. **Analyze recording:** upload an authorized video and optional aligned audio. Inputs are staged temporarily, then removed on normal exit or handled error. Use trusted local files only. Recording analysis does not recognize registered students. Chat remains a local keyword preview with session history, files, image and voice previews; no LLM, transcription or attachment analysis.
6. **Protected student portal:** learners can sign in with enrollment number and password to see only their own recent attendance and optional attendance summary. This portal is unavailable in demo mode. Withdraw face consent to erase photo and template. Ask the instructor for corrections. No named activity profile is created.

## Architecture and outputs

- Milestones 1–2: configuration validation, OpenCV frontal/profile detection, geometric tracking, cumulative presence and motion features. Anonymous tracks can split or switch at crossings. Named LBPH matches are candidates, not proof of identity. A confirmed label can still be misassigned. Presence accrues between consecutive matching samples, capped for gaps and bounded by elapsed time. Compare raw duration before rounding. Unknown, unseen or unverified roster entries cannot automatically become present.
- Milestones 3–4: Classroom shares sampled frames between the registry and FaceTracker. Optional LiveAudioRecorder supplies a bounded callback buffer aligned by monotonic time. Completed windows generate provisional updates. Under-covered live windows fall back to visual evidence. SessionPipeline combines observations and audio metrics through MultimodalAgent and EngagementScorer. The default 10-second windows use presence, frontal fraction, motion and room audio (15/40/20/25%; visual only 20/55/25%). Below 30% visible coverage the track is not scored. Low below 40, high from 70. Labels reflect the formula only. Room speech activity is not speaker identification. Flux is a diagnostic, not a validated speech feature. Live noise floors are estimated per window; batch audio uses the whole clip.
- Milestones 5–6: rule-based teaching prompts with evidence, optional anonymous reflection and Streamlit review. A UUID ties attendance_sessions.session_key to reports, the session directory, manifest, summary, CSV rows and JSON items. Configuration stays directly reusable and belongs to the manifest. One SQLite transaction commits the roster and recoverable live report. A same-filesystem directory rename publishes the anonymous bundle. Missing or corrupted live folders are rebuilt from SQLite (damaged copies are quarantined) on authorized dashboard load. Retries with the same key return the original rows. Independent CLI and recorded reports are file-only.
- Outputs: session_&lt;uuid&gt;/ contains manifest.json, attendance.csv, participant_engagement.csv, class_timeline.csv, optional audio_metrics.csv, suggestions.json, student_analytics.json, summary.json and config_used.json. Named records stay in SQLite unless explicitly exported. Report downloads and backups require their own access and retention controls.

## Migration, retention and recovery

Stop other writers first. Back up before opening an older installation. The host backup command snapshots SQLite without initializing the application. Use a new destination. Restore only into a fresh directory with the same secret:

```sh
python -m attendance_agent.admin backup /private/location/registry.enc
ATTENDANCE_DATA_DIR=/private/location/restored python -m attendance_agent.admin restore /private/location/registry.enc
```

The encrypted archive includes recognized session reports beside the registry; protect other exports separately. Stop all writers for consistency. Test recovery in isolation before switching roots. Restore verifies integrity and foreign keys and refuses to overwrite an existing database. Protect backups and reconcile withdrawals before restoring service.

Initialization retains students, student_accounts, instructor_accounts, attendance_sessions and attendance_records; adds missing verification state, stable session keys, reports, consent events, corrections and login_attempts. Legacy session keys do not imply a match to old anonymous reports. Existing photo/template bytes are **not** silently deleted or converted. They remain sensitive, potentially plaintext, and are excluded from training until authorized replacement. Use Replace enrollment template with renewed permission or withdraw consent. New photo bytes are discarded after enrollment; new templates are Fernet encrypted. Withdrawal clears active photo/template fields and invalidates model use on the next recognition check. It does not erase historical attendance or backups.

SQLite is restricted to 0600 on POSIX; use Windows ACLs separately. **Names, attendance, logs of corrections and legacy data are not database-encrypted**: encrypted host storage and protected backups are required. Set ATTENDANCE_TEMPLATE_DAYS to a positive integer for expiry of post-migration templates on instructor dashboard initialization/rerun or model training. Default 0 means no automatic expiry. Review active consent before each session. Retain records, reports and backups only for the institution-approved period; the operator must approve retirement and reconcile external copies. No automatic general-record purge. Temporary FFmpeg WAV files and uploads may survive an abrupt host crash. Chat content remains in Streamlit session memory until cleared or expired. Do not upload sensitive material to chat.

## CLI and verification

```sh
python -m attendance_agent --help
python -m attendance_agent --demo --no-audio
python -m attendance_agent --video classroom.mp4 --audio room.wav --config config.example.json
python -m attendance_agent --camera 0 --max-seconds 60 --no-audio
python -m compileall -q attendance_agent dashboard
python -m pytest -v
python scripts/verify_features.py
python -m coverage run --source=attendance_agent,dashboard,streamlit_app -m pytest
python -m coverage report -m
```

CLI camera mode is anonymous, uses the microphone unless disabled, and requires prior permission. Use --out to match a custom dashboard directory. Use Streamlit preview instead of --show. Server-side VideoCapture(0) accesses the host, not a remote visitor's camera. Browser photo and chat microphone widgets are separate. Do not expose this local deployment publicly. Cloud disks may be ephemeral. No field accuracy, lighting robustness, long-session drift, Windows runtime or public-cloud readiness is claimed. Classroom recommendations are advisory; instructors remain responsible for review.

## Local operations and privacy

Run `python launch.py --check` from the checkout (or use its absolute path) for dependency and media diagnostics, then `python launch.py` for loopback-only service. Use constraints-local.txt with pip's -c option to reproduce direct versions on the tested Python 3.12 Mac; this is not a full lockfile. Never mix OpenCV wheels.

- Students can request deletion or withdraw face consent. In Account and consent administration, the instructor verifies identity, records a request if necessary, selects retain (pseudonymous attendance) or erase (including associated corrections), enters an approved policy reference without personal details and types ERASE followed by a space and the displayed ID. Approval removes credentials, identifying fields and biometrics; a tombstone and audit history remain. Review separate exports and prior archives independently. Logical deletion is not secure erasure of SQLite pages, journals, snapshots or media.
- With writers stopped and an encrypted recovery copy verified, run `python -m attendance_agent.admin legacy` for inventory. Only after authorization run the same command with `--apply` and type REMOVE LEGACY. Keep the correct key available. Re-enroll only with fresh consent.
- Restore clears student logins and biometric material. Keep the host isolated: reconcile subsequent deletions, retention and instructor access against independent records before `python -m attendance_agent.admin release-restore` and RECONCILED. The dashboard hold is not a host access control. Reprovision accounts and obtain fresh consent. Never use an old backup directly as the live database.
- Set ATTENDANCE_BACKUP_DAYS to a positive policy duration. Inspect with `python -m attendance_agent.admin retire PATH`; add `--apply` and type DELETE followed by a space and the archive filename only when eligible and authorized. Undated archives require separate review. Restrict access to quarantined reports and dispose of them under the same policy.
- Review conflicts, gaps and re-entry manually; pending review is not confirmed absence. Use manual attendance if identity is uncertain. Live sessions are limited to four hours, 10,000 tracks and 100,000 feature rows. Split large classes or recordings before reaching limits. Monitor memory; backups and batch processing are not constant-space.
