"""Optional Streamlit dashboard (Activity 6.2).

Run:  streamlit run streamlit_app.py
Reads saved sessions from ./output (or generates a synthetic demo session).
"""
import json
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pandas as pd
import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from attendance_agent.config import Config  # noqa: E402
from attendance_agent.demo import build_demo  # noqa: E402
from attendance_agent.pipeline import SessionPipeline  # noqa: E402
from attendance_agent.registry import StudentRegistry
from attendance_agent.classroom import Classroom
from attendance_agent.storage import recover, restore_pending
from dashboard.workflows import load_saved, recorded, named_attendance, review_labels  # noqa: E402
from dashboard.chat_ui import render_chat_page  # noqa: E402


def _update_live_state(state: dict, **updates) -> None:
    with state["lock"]:
        state.update(updates)


def _run_live_attendance(state: dict, registry: StudentRegistry, duration: float,
                         required_seconds: float, confidence_threshold: float,
                         students: dict[int, dict]) -> None:
    student_names = {student_id: data["name"] for student_id, data in students.items()}

    def on_frame(frame) -> None:
        if time.monotonic() - state["heartbeat"] > 30:
            state["stop_event"].set()
        _update_live_state(state, frame=frame.copy())

    def on_progress(fraction: float, elapsed: float) -> None:
        _update_live_state(state, fraction=fraction, elapsed=elapsed)

    def on_recognition(student_ids: set[int]) -> None:
        with state["lock"]:
            new_candidates = student_ids - state["candidate_ids"]
            state["candidate_ids"].update(student_ids)
            state["announcements"].extend(
                student_names[student_id]
                for student_id in sorted(new_candidates)
                if student_id in student_names
            )

    def review(ids, issue):
        with state["lock"]:
            for sid in ids:
                state["confirmed_mapping"].pop(sid, None)
                state["candidate_ids"].discard(sid)
            state["review_warning"] = issue

    def resolve_identities(candidate_ids: set[int]) -> set[int]:
        with state["lock"]:
            return {
                state["confirmed_mapping"][candidate_id]
                for candidate_id in candidate_ids
                if candidate_id in state["confirmed_mapping"]
            }

    def on_attendance(presence: dict[int, float]) -> None:
        _update_live_state(state, presence=presence)

    def on_detection(count: int) -> None:
        _update_live_state(state, detected_people=count)

    def verified_ids() -> set[int]:
        with state["lock"]:
            return set(state["confirmed_mapping"].values())

    try:
        coordinator = Classroom(registry, OUT, state["microphone"],
                                update=lambda **changes: _update_live_state(state, **changes))
        records = coordinator.run(
            duration_seconds=duration,
            required_presence_seconds=required_seconds,
            confidence_threshold=confidence_threshold,
            progress_callback=on_progress,
            frame_callback=on_frame,
            stop_event=state["stop_event"],
            recognition_callback=on_recognition,
            review_callback=review,
            identity_resolver=resolve_identities,
            attendance_callback=on_attendance,
            detection_callback=on_detection,
            verified_ids_callback=verified_ids,
        )
        _update_live_state(state, records=records)
    except Exception:
        _update_live_state(state, error=True)
    finally:
        _update_live_state(state, done=True, frame=None, students={}, announcements=[])


@st.fragment(run_every=0.25)
def _render_active_live_session() -> None:
    state = st.session_state.get("live_attendance_state")
    if state is None:
        return
    if not registry.identity:
        state["stop_event"].set()
        st.rerun(scope="app")
    registry.require()
    with state["lock"]:
        state["heartbeat"] = time.monotonic()
        frame = state.get("frame")
        fraction = state.get("fraction", 0.0)
        elapsed = state.get("elapsed", 0.0)
        done = state.get("done", False)
        stop_requested = state["stop_event"].is_set()
        announcements = list(state["announcements"])
        state["announcements"].clear()
        candidates = set(state["candidate_ids"])
        confirmed_mapping = dict(state["confirmed_mapping"])
        students = dict(state["students"])
        presence = dict(state["presence"])
        required_seconds = state["required_seconds"]
        detected_people = state["detected_people"]

    if done:
        st.rerun(scope="app")

    for name in announcements:
        st.toast(
            f"Possible match: {name}. Confirm this identity before attendance is credited.",
            icon="👤",
        )

    if frame is not None:
        st.image(frame, channels="BGR", caption="Live attendance camera")
    st.progress(
        fraction,
        text=("Stopping attendance…" if stop_requested
               else f"Attendance running: {elapsed:.0f}s elapsed"),
    )
    st.metric("Detected people", detected_people)
    st.caption(f"Camera: {'active' if frame is not None else 'starting'} · Microphone: {state.get('mic_status', 'starting')} · "
               f"Verified above threshold: {sum(value >= required_seconds for value in presence.values())}")
    st.write("Latest completed window · provisional activity:", state.get("activity", "—"),
             "· room audio:", state.get("audio_activity", "—"))
    if len(state.get("trend", [])) > 1:
        st.line_chart(pd.DataFrame({"Recent activity": state["trend"]}), height=150)
    for item in state.get("advisory", []):
        st.info(item["suggestion"])
    if state.get("processing"):
        st.info("Finalizing classroom report…")

    if state.get("review_warning"):
        st.warning("Review required: " + state["review_warning"] + ". Reconfirm returning candidates.")
    if candidates:
        st.subheader("Identity verification")
        st.caption(
            "Camera recognition produces candidates only. Attendance time is credited "
            "after an administrator confirms or corrects each identity."
        )
        student_ids = sorted(students)
        for candidate_id in sorted(candidates):
            if candidate_id in confirmed_mapping:
                actual_id = confirmed_mapping[candidate_id]
                st.success(
                    f"Verified: {students[actual_id]['name']} "
                    f"(ID {students[actual_id]['enrollment_number']})"
                )
                continue
            candidate = students.get(candidate_id)
            candidate_label = (
                f"{candidate['name']} (ID {candidate['enrollment_number']})"
                if candidate else "Unknown"
            )
            st.warning(f"Unverified identity candidate: {candidate_label}")
            available = [
                student_id for student_id in student_ids
                if student_id not in confirmed_mapping.values()
            ]
            options = [0] + available
            selected = st.selectbox(
                "Confirm or correct this identity",
                options,
                format_func=lambda student_id: (
                    "Select a verified student"
                    if student_id == 0 else
                    f"{students[student_id]['name']} "
                    f"(ID {students[student_id]['enrollment_number']})"
                ),
                key=f"identity_correction_{candidate_id}",
            )
            if st.button(
                "Confirm identity",
                key=f"confirm_identity_{candidate_id}",
                disabled=selected == 0,
            ):
                with state["lock"]:
                    if candidate_id not in state["candidate_ids"] or selected in state["confirmed_mapping"].values():
                        st.warning("Candidate changed. Review again.")
                        return
                    state["confirmed_mapping"][candidate_id] = selected
                st.toast(f"Identity confirmed: {students[selected]['name']}", icon="✅")
                st.rerun(scope="fragment")

    if students:
        rows = []
        for student_id, student in students.items():
            seconds = presence.get(student_id, 0.0)
            verified = student_id in confirmed_mapping.values()
            rows.append({
                "student_id": student["enrollment_number"],
                "student_name": student["name"],
                "verification": "Verified" if verified else "Unverified",
                "attendance_seconds": seconds,
                "progress": round(min(seconds / required_seconds, 1.0) * 100, 1),
                "status": "Present" if verified and seconds >= required_seconds else "Pending",
            })
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    if not done:
        if st.button(
            "Stop Attendance",
            type="primary",
            icon=":material/stop_circle:",
            disabled=stop_requested,
            key="stop_attendance",
        ):
            state["stop_event"].set()
            st.rerun(scope="fragment")

st.set_page_config(page_title="EngageAgent | Attendance & Engagement", layout="wide")
stylesheet = Path(__file__).with_name("styles.css").read_text(encoding="utf-8")
st.markdown(f"<style>{stylesheet}</style>", unsafe_allow_html=True)

FEATURE_PAGES = [
    ("recorded", "movie", "Analyze recording", "Process an authorized classroom video locally."),
    ("chat", "auto_awesome", "Chat with your agent",
     "Ask questions about attendance and engagement."),
    ("attendance", "how_to_reg", "Presence-based attendance",
     "Review participant presence and export attendance records."),
    ("registration", "person_add", "Student registry",
     "Manage consent-based student records."),
    ("live_attendance", "videocam", "Live camera sessions",
     "Run a timed webcam attendance session."),
    ("engagement", "query_stats", "Engagement trends",
     "Review engagement and room-signal trends."),
    ("instructor_notes", "lightbulb", "Instructor notes",
     "Explore the evidence behind teaching prompts."),
    ("learner_view", "person_search", "Individual learner summaries",
     "Review a learner's own session summary."),
]

FEATURE_PAGE_TITLES = {page: title for page, _, title, _ in FEATURE_PAGES}


def render_feature_cards() -> None:
    with st.container(key="feature_cards"):
        for row_start in range(0, len(FEATURE_PAGES), 3):
            columns = st.columns(3)
            for column, (page, icon, title, description) in zip(
                columns, FEATURE_PAGES[row_start:row_start + 3]
            ):
                with column, st.container(border=True):
                    st.markdown(f"### :material/{icon}: {title}")
                    st.write(description)
                    if st.button(
                        "Open feature",
                        key=f"open_feature_{page}",
                        icon=":material/arrow_forward:",
                        width="stretch",
                    ):
                        st.session_state["instructor_page"] = page
                        st.rerun()


OUT = Path(os.environ.get("ATTENDANCE_DATA_DIR", "output"))
try:
    if "registry" not in st.session_state:
        st.session_state.registry = StudentRegistry(OUT / "student_registry.sqlite3")
    registry = st.session_state.registry
except (ValueError, OSError, sqlite3.Error):
    st.error("Could not open the local registry. Check storage permissions.")
    st.stop()
if restore_pending(registry):
    st.warning("Restored data is locked. The host must reconcile privacy requests before releasing access.")
    st.stop()
if not registry.demo_mode and not registry.identity and st.session_state.get("was_authenticated"):
    st.session_state.clear()
    st.rerun()
if not registry.demo_mode and not registry.identity:
    if not registry.has_instructor_accounts():
        st.info("Initialize the instructor from the host terminal: python -m attendance_agent.admin init")
        st.stop()
    st.title("Sign in")
    with st.form("login", clear_on_submit=True):
        role = st.radio("Account", ["Instructor", "Student"])
        username = st.text_input("Username or enrollment number")
        password = st.text_input("Password", type="password", max_chars=1024)
        if st.form_submit_button("Sign in"):
            if registry.login(role.lower(), username, password):
                st.rerun()
            st.error("Sign-in failed. After five attempts wait five minutes.")
    st.stop()

if not registry.demo_mode:
    st.session_state.was_authenticated = True
    if st.sidebar.button("Sign out"):
        active = st.session_state.get("live_attendance_state")
        if active and not active["done"]:
            active["stop_event"].set()
            active["worker"].join(timeout=3)
        registry.logout()
        st.session_state.clear()
        st.query_params.clear()
        st.rerun()

if registry.identity[0] == "student":
    sid = registry.identity[1]
    st.title("My attendance")
    st.caption("Only your attendance is shown. Contact your instructor to request a correction.")
    history = registry.student_attendance(sid)
    for row in history:
        if row["verification_status"] != "verified":
            row["status"] = "Pending review"
    if history:
        st.dataframe(pd.DataFrame(history), hide_index=True)
        if st.checkbox("Show my attendance summary"):
            st.write(f"Present in {sum(x['status']=='present' for x in history)} of {len(history)} recent records.")
    else:
        st.info("No attendance records yet.")
    if st.button("Request deletion of my student data"):
        registry.request_deletion(sid)
        st.success("Request logged for review. Withdraw consent separately to stop face use now.")
    if st.button("Withdraw face consent and erase my photo and template"):
        registry.withdraw(sid)
        st.success("Face data erased. Use manual attendance.")
    st.stop()
registry.require()
st.session_state["instructor_page"] = st.session_state.get("instructor_page", "home")
requested_feature = st.query_params.get("feature")
if requested_feature is not None:
    if requested_feature == "home":
        st.session_state["instructor_page"] = "home"
        del st.query_params["feature"]
    elif requested_feature in FEATURE_PAGE_TITLES:
        st.session_state["instructor_page"] = requested_feature
    else:
        st.session_state["instructor_page"] = "home"
        del st.query_params["feature"]
try:
    registry.expire_templates()
    recover(registry, OUT)
except (OSError, ValueError, sqlite3.Error):
    st.warning("A saved report could not be restored. Check storage permissions.")
sessions = sorted([p for p in OUT.glob("session_*") if p.is_dir() and not p.is_symlink()],
                  key=lambda p: p.stat().st_mtime_ns, reverse=True)
active = st.session_state.get("live_attendance_state")
if active and not active["done"]:
    st.session_state.instructor_page = "live_attendance"
if active and active["done"] and active.get("session_key") and not active.get("selected"):
    st.session_state.pending_session = "session_" + active["session_key"]
    active["selected"] = True
if "pending_session" in st.session_state:
    st.session_state.selected_session = st.session_state.pop("pending_session")
session_options = ["(synthetic demo)"] + [p.name for p in sessions]

if st.session_state.get("selected_session") not in session_options:
    st.session_state["selected_session"] = session_options[0]
if st.session_state.get("attendance_filter") not in {"Everyone", "Present", "Absent"}:
    st.session_state["attendance_filter"] = "Everyone"


def reset_dashboard_filters() -> None:
    st.session_state["selected_session"] = session_options[0]
    st.session_state["attendance_filter"] = "Everyone"


with st.sidebar:
    st.markdown("### EngageAgent")
    st.caption("Session insights and student records stay on this machine.")
    st.selectbox("Selected session", session_options, key="selected_session")
    st.selectbox(
        "Attendance status",
        ["Everyone", "Present", "Absent"],
        key="attendance_filter",
        help="Used on the attendance page.",
    )
    st.button(
        "Reset filters",
        icon=":material/filter_alt_off:",
        key="reset_dashboard_filters",
        on_click=reset_dashboard_filters,
        width="stretch",
    )
    if registry.demo_mode:
        st.info("Trusted local demonstration · disposable records only · not for real student data")
    else:
        st.warning("Instructor workspace · Sign out before leaving this device.")

choice = st.session_state["selected_session"]
try:
    with st.spinner("Loading student registry…"):
        registered = registry.list_students()
except sqlite3.Error as error:
    st.error("Could not load student records from the local registry.")
    st.stop()
st.sidebar.caption(
    f"{len(sessions)} saved session{'s' if len(sessions) != 1 else ''} · "
    f"{len(registered)} registered students"
)


@st.cache_data
def load_demo():
    cfg = Config()
    pipe = SessionPipeline(cfg)
    obs, dt, dur, audio = build_demo(cfg)
    r = pipe.analyse(obs, dt, dur, audio)
    r.summary.update(source="synthetic", status="demo")
    return (pd.DataFrame(r.attendance), r.class_timeline, r.participant_scores,
            r.suggestions, r.student_analytics, r.summary)


def render_time_series(
    data: pd.DataFrame,
    value_column: str,
    title: str,
    y_label: str,
    alt_text: str,
) -> None:
    if "t_start" not in data or value_column not in data:
        st.info(f"{title} is unavailable for this session.")
        return
    chart_data = pd.DataFrame({
        "Time (minutes)": data["t_start"] / 60,
        y_label: data[value_column],
    }).dropna()
    if chart_data.empty:
        st.info(f"No {title.casefold()} data is available for this session.")
        return
    st.subheader(title)
    st.line_chart(
        chart_data,
        x="Time (minutes)",
        y=y_label,
        x_label="Time (minutes)",
        y_label=y_label,
        color="#7C3AED",
        height=280,
        width="stretch",
        alt=alt_text,
    )


def render_presence_chart(data: pd.DataFrame) -> None:
    if data.empty or not {"participant_id", "presence_seconds", "status"}.issubset(data.columns):
        st.info("Presence-duration chart is not available for this session.")
        return
    chart_data = data[["participant_id", "presence_seconds"]].rename(
        columns={
            "participant_id": "participant",
            "presence_seconds": "seconds",
        }
    )
    st.subheader("Cumulative presence by participant")
    st.bar_chart(
        chart_data,
        x="participant",
        y="seconds",
        horizontal=True,
        color="#7C3AED",
        x_label="Participant",
        y_label="Time present (seconds)",
        height=max(220, min(420, 26 * len(chart_data))),
        width="stretch",
        alt="Horizontal bar chart of cumulative presence in seconds for each participant. "
            "The table also shows each participant's attendance status.",
    )


try:
    with st.spinner("Loading selected session…"):
        att, timeline, scores, suggestions, students, summary = (
            load_demo() if choice == "(synthetic demo)" else load_saved(OUT / choice)
        )
except (OSError, ValueError) as error:
    st.error(
        "Could not load the selected session. Check that its saved files are readable, "
        f"then choose another session. "
    )
    st.stop()

current_page = st.session_state.get("instructor_page", "home")
if current_page != "home" and current_page not in FEATURE_PAGE_TITLES:
    current_page = "home"
    st.session_state["instructor_page"] = "home"

if current_page == "home":
    st.title("Attendance & Engagement")
    st.caption(
        "Classroom session insights, attendance, and engagement signals. "
        "Engagement is a trend for reflection, not an individual score."
    )
else:
    if st.button("← Home", key="feature_page_home"):
        st.session_state["instructor_page"] = "home"
        st.query_params.clear()
        st.rerun()
    st.title(FEATURE_PAGE_TITLES[current_page])
    st.caption(
        f"Selected session: {'Synthetic demo' if choice == '(synthetic demo)' else choice}"
    )

if st.session_state.get("chat_context") != choice:
    for field in list(st.session_state):
        if field.startswith("chat_"):
            del st.session_state[field]
    st.session_state.chat_context = choice
session_id = summary.get("session_id")
named = registry.recent_attendance(-1, session_id) if session_id else []
st.caption(f"Source: {summary['source']} · {summary['status']} · {summary.get('session_start','—')} · "
           f"ID: {session_id or choice} · Video{' + classroom audio' if summary.get('audio_available') else ' · audio unavailable'} · "
           f"{len(suggestions)} advisory notes")
if named:
    st.info(f"Verified present: {sum(r['status']=='present' and r['verification_status']=='verified' for r in named)} / {len(named)} registered")
st.caption("Anonymous activity uses visible movement and head direction, not mental attention, learning or grades. Missing signals are not zero.")
if current_page == "recorded":
    recorded(registry, OUT)
with_home = current_page == "home"
if current_page == "chat":
    st.info("Local preview only · no language model, file analysis or transcription.")
    render_chat_page(summary)
elif with_home:
    st.header("Workspace")
    st.caption("Choose an area to explore, or review the selected session below.")
    render_feature_cards()

    st.header("Selected session overview")
    st.download_button("Download aggregate classroom report", json.dumps({
        "summary": summary, "timeline": json.loads(timeline.to_json(orient="records")),
        "recommendations": suggestions}, indent=2), "classroom.json", "application/json")
    with st.container(border=True):
        metric_columns = st.columns(4)
        metric_columns[0].metric(
            "Session length",
            f"{summary['duration_seconds']:.1f} s",
        )
        metric_columns[1].metric(
            "Anonymous tracks above threshold",
            f"{summary['participants_present']} / {summary['participants_detected']}",
            help="Participants above the cumulative presence threshold.",
        )
        engagement = summary.get("mean_class_engagement")
        metric_columns[2].metric(
            "Mean class engagement",
            f"{engagement:.1f} / 100" if engagement is not None else "—",
            help="A session trend for reflection, not a grade or individual score.",
        )
        noise = summary.get("mean_noise_db")
        metric_columns[3].metric(
            "Mean room noise",
            f"{noise:.1f} dBFS" if noise is not None else "—",
        )

    attendance_tab, engagement_tab, notes_tab = st.tabs(
        ["Attendance", "Engagement", "Instructor notes"],
        on_change="rerun",
    )
    if attendance_tab.open:
        with attendance_tab, st.container(border=True):
            st.caption(
                "Presence is cumulative. A brief detection alone does not count as attendance."
            )
            if att.empty:
                st.info("No attendance records are available for this session.")
            else:
                render_presence_chart(att)
                st.dataframe(
                    att[["participant_id", "status", "presence_seconds", "presence_percent",
                         "first_seen", "last_seen"]],
                    hide_index=True,
                    width="stretch",
                    column_config={
                        "participant_id": st.column_config.TextColumn("Participant"),
                        "status": st.column_config.TextColumn("Attendance status"),
                        "presence_seconds": st.column_config.NumberColumn("Time present", format="%.1f s"),
                        "presence_percent": st.column_config.ProgressColumn(
                            "Session coverage", min_value=0, max_value=100, format="%.0f%%"
                        ),
                        "first_seen": st.column_config.TextColumn("First seen"),
                        "last_seen": st.column_config.TextColumn("Last seen"),
                    },
                )
    if engagement_tab.open:
        with engagement_tab, st.container(border=True):
            st.caption("Class-level signals across time windows; these are not individual judgments.")
            render_time_series(
                timeline,
                "class_engagement",
                "Class engagement",
                "Engagement (0–100)",
                "Line chart of class engagement by minute. This is a class-level trend.",
            )
    if notes_tab.open:
        with notes_tab, st.container(border=True):
            if suggestions:
                for suggestion in suggestions[:2]:
                    st.info(
                        f"**{suggestion['priority'].upper()} · {suggestion['time_range']}**  \n"
                        f"{suggestion['suggestion']}"
                    )
            else:
                st.success("No instructor notes were generated for this session.")

if current_page == "attendance":
    named_attendance(registry, named, registered)
    st.subheader("Anonymous visibility · not official attendance")
    st.caption(
        "Attendance is based on cumulative presence. Review records before using them officially."
    )
    if att.empty:
        st.info("No attendance records are available for this session.")
    else:
        attendance_view = att
        status_filter = st.session_state["attendance_filter"]
        if status_filter != "Everyone":
            attendance_view = att[att["status"].str.casefold() == status_filter.casefold()]
        with st.container(border=True):
            metric_columns = st.columns(3)
            present_count = int((att["status"] == "present").sum())
            metric_columns[0].metric("Marked present", f"{present_count} / {len(att)}")
            metric_columns[1].metric("Showing", len(attendance_view))
            metric_columns[2].download_button(
                "Download attendance CSV",
                data=attendance_view.to_csv(index=False).encode("utf-8"),
                file_name=f"{choice.removeprefix('session_')}_attendance.csv",
                mime="text/csv",
                width="stretch",
            )
        if attendance_view.empty:
            st.info(f"No {status_filter.casefold()} attendance records match this session.")
        else:
            table_tab, chart_tab = st.tabs(
                ["Attendance table", "Presence chart"],
                on_change="rerun",
            )
            if table_tab.open:
                with table_tab, st.container(border=True):
                    st.dataframe(
                        attendance_view,
                        hide_index=True,
                        width="stretch",
                        column_config={
                            "participant_id": st.column_config.TextColumn("Participant"),
                            "status": st.column_config.TextColumn("Attendance status"),
                            "presence_seconds": st.column_config.NumberColumn(
                                "Time present", format="%.1f s"
                            ),
                            "presence_percent": st.column_config.ProgressColumn(
                                "Session coverage", min_value=0, max_value=100, format="%.0f%%"
                            ),
                            "first_seen": st.column_config.TextColumn("First seen"),
                            "last_seen": st.column_config.TextColumn("Last seen"),
                        },
                    )
            if chart_tab.open:
                with chart_tab, st.container(border=True):
                    render_presence_chart(attendance_view)

if current_page == "registration":
    st.caption(
        "Add an authorized student record. Only an encrypted template is retained for new face enrollments."
    )
    details, photo_column = st.columns([1, 1.15], gap="large")
    with details:
        with st.container(border=True):
            st.header("Student details")
            name = st.text_input("Full name", key="student_name", placeholder="e.g. Alex Morgan")
            institution = st.text_input(
                "School or college", key="student_institution", placeholder="Institution name"
            )
            enrollment_number = st.text_input(
                "Enrollment number", key="student_enrollment", placeholder="Unique student ID"
            )
            consent = st.checkbox(
                "I have the student's permission to process this photo and retain an encrypted face template."
            )
    with photo_column:
        with st.container(border=True):
            st.header("Student photo")
            image_source = st.radio(
                "Choose a photo source",
                ["Take a photo", "Upload a photo", "Manual only"],
                horizontal=True,
                key="student_photo_source",
            )
            if image_source == "Take a photo":
                photo_file = st.camera_input(
                    "Capture a clear, front-facing photo",
                    key="student_camera",
                    help=(
                        "Select Take Photo to start the camera, then allow access in your "
                        "browser. Camera access requires localhost or HTTPS."
                    ),
                )
                st.caption(
                    "Select **Take Photo** in the camera control, then allow camera access "
                    "when your browser asks. Camera access requires localhost or HTTPS. "
                    "If access was blocked before, enable it in your browser's site settings."
                )
            elif image_source == "Upload a photo":
                photo_file = st.file_uploader(
                    "Upload a clear, front-facing photo",
                    type=["jpg", "jpeg", "png"],
                    key="student_photo",
                )
            else:
                photo_file = None
            if photo_file is not None:
                try:
                    st.image(photo_file, caption="Photo to be registered", width=220)
                except Exception:
                    st.error("Choose a readable image.")
                    photo_file = None
    if st.button("Register student", type="primary"):
        if not consent and image_source != "Manual only":
            st.error("Confirm the student's permission before registering.")
        elif photo_file is None and image_source != "Manual only":
            st.error("Capture or upload a photo before registering.")
        else:
            try:
                student_id = registry.register_student(
                    name, institution, enrollment_number, photo_file.getvalue() if photo_file else None, consent=consent
                )
            except ValueError as error:
                st.error(str(error))
            except sqlite3.IntegrityError:
                st.error("That enrollment number is already registered.")
            except sqlite3.Error as error:
                st.error("Could not save this student record.")
            except RuntimeError as error:
                st.error("Unable to process this photo. Check the local vision installation.")
            else:
                st.success(f"Student registered (database ID {student_id}).")

    with st.container(border=True):
        st.header(f"Registered students · {len(registered)}")
        if registered:
            st.dataframe(
                pd.DataFrame(registered),
                hide_index=True,
                width="stretch",
                column_config={
                    "id": None,
                    "name": st.column_config.TextColumn("Student"),
                    "institution": st.column_config.TextColumn("School / college"),
                    "enrollment_number": st.column_config.TextColumn("Enrollment no."),
                    "created_at": st.column_config.DatetimeColumn("Registered"),
                },
            )
        else:
            st.info("Your directory is empty. Add a student above to prepare for face attendance.")

    if registered:
        with st.expander("Account and consent administration"):
            member = st.selectbox("Student enrollment", registered, format_func=lambda r: r["enrollment_number"])
            with st.form("provision", clear_on_submit=True):
                secret = st.text_input("Student password (12+ characters)", type="password")
                if st.form_submit_button("Create student account"):
                    try:
                        registry.create_student_account(member["enrollment_number"], secret)
                        st.success("Account created.")
                    except (ValueError, sqlite3.Error):
                        st.error("Check enrollment, existing account and password length.")
            with st.form("renew", clear_on_submit=True):
                renewal = st.file_uploader("New enrollment photo", type=["png", "jpg", "jpeg"])
                confirmed = st.checkbox("I confirm renewed permission to replace the face template.")
                if st.form_submit_button("Replace enrollment template"):
                    try:
                        registry.renew_face(member["id"], renewal.getvalue() if renewal else b"", consent=confirmed)
                        st.success("Replaced the template and removed any saved enrollment photo.")
                    except (ValueError, sqlite3.Error):
                        st.error("Check consent, image, key and storage.")
            member_id = member["id"]
            if member_id in registry.pending_requests():
                st.warning("Deletion requested. Verify identity and retention policy. This permanently removes access, identifiers and biometrics.")
                with st.form(f"erase_{member_id}", clear_on_submit=True):
                    disposition = st.radio("Attendance policy", ["retain", "erase"])
                    policy = st.text_input("Approved policy reference (no personal data)")
                    confirm = st.text_input(f"Type ERASE {member_id} to confirm permanent deletion")
                    if st.form_submit_button("Approve irreversible deletion"):
                        try:
                            registry.complete_deletion(member_id, disposition, policy, confirm)
                            st.rerun()
                        except ValueError:
                            st.error("Check the confirmation and approval reference.")
            elif st.button("Log verified deletion request"):
                registry.request_deletion(member_id)
                st.rerun()
            if st.button("Withdraw consent and erase selected face data"):
                registry.withdraw(member["id"])
                st.success("Face data erased.")

if current_page == "live_attendance":
    st.caption("Recognized presence accumulates during the class and is saved when the session ends.")
    st.warning(
        "Face recognition can be wrong or miss students. Review saved records before treating them "
        "as official attendance."
    )
    st.caption(
        "Local processing only: the webcam feed is not saved or sent to a service. "
        "Named attendance and separate anonymous activity reports are saved locally."
    )
    with st.container(border=True):
        st.header("Session settings")
        st.info(
            "Start the session to open the system camera. The live preview will remain visible "
            "until the attendance session ends. Allow camera access if your operating system asks."
        )
        duration_minutes = st.number_input(
            "Session duration (minutes)", min_value=1, max_value=240, value=45, step=1
        )
        presence_col, threshold_col = st.columns(2)
        required_seconds = presence_col.number_input(
            "Seconds required to mark present", min_value=1, max_value=3600, value=30, step=5
        )
        confidence_threshold = threshold_col.slider(
            "Face-match confidence limit (lower is stricter)",
            min_value=20,
            max_value=100,
            value=60,
        )
        camera_consent = st.checkbox("I confirm authorization for classroom capture and face matching for everyone in view.")
        microphone = st.checkbox("Enable microphone · I have permission for classroom audio", value=False)
        live_state = st.session_state.get("live_attendance_state")
        if live_state is not None and not live_state.get("done", False):
            _render_active_live_session()
        elif live_state is not None and live_state.get("done", False):
            if live_state.get("error") is not None:
                st.error("Session failed. Check the camera, consented enrollments and storage.")
            else:
                report = pd.DataFrame(registry.recent_attendance(-1, live_state["session_key"]))
                st.success("Attendance session completed and saved to the local database.")
                st.dataframe(review_labels(report), hide_index=True, width="stretch")
            if live_state.get("publication_pending") and not (OUT / ("session_" + live_state["session_key"])).exists():
                st.warning("Attendance saved. Report publication will retry on reload.")
            if st.button("Start another attendance session", key="new_attendance_session"):
                del st.session_state["live_attendance_state"]
                st.rerun()
        elif st.button(
            "Start camera attendance",
            type="primary",
            icon=":material/videocam:",
        ):
            if not camera_consent:
                st.error("Confirm camera permission or use manual attendance.")
            elif required_seconds > duration_minutes * 60:
                st.error("Required presence cannot exceed session duration.")
            elif not registered:
                st.error("Register at least one student before starting attendance.")
            else:
                state = {
                    "microphone": microphone,
                    "heartbeat": time.monotonic(),
                    "lock": threading.Lock(),
                    "stop_event": threading.Event(),
                    "frame": None,
                    "fraction": 0.0,
                    "elapsed": 0.0,
                    "done": False,
                    "records": [],
                    "error": None,
                    "recognized_ids": set(),
                    "announcements": [],
                    "candidate_ids": set(),
                    "confirmed_mapping": {},
                    "students": {
                        int(student["id"]): student for student in registered
                    },
                    "presence": {},
                    "required_seconds": float(required_seconds),
                    "detected_people": 0,
                }
                worker = threading.Thread(
                    target=_run_live_attendance,
                    args=(
                        state,
                        registry,
                        float(duration_minutes * 60),
                        float(required_seconds),
                        float(confidence_threshold),
                        {int(student["id"]): student for student in registered},
                    ),
                    daemon=True,
                    name="live-attendance-camera",
                )
                state["worker"] = worker
                st.session_state["live_attendance_state"] = state
                worker.start()
                st.rerun()

    try:
        with st.spinner("Loading recent attendance…"):
            history = registry.recent_attendance()
    except sqlite3.Error as error:
        st.error("Could not load recent attendance from the local registry.")
    else:
        with st.container(border=True):
            st.subheader("Recent attendance history")
            if history:
                st.dataframe(review_labels(pd.DataFrame(history)), hide_index=True, width="stretch")
            else:
                st.info("No saved live-attendance sessions are available yet.")

if current_page == "engagement":
    if summary.get("timing"):
        with st.expander("Capture timing and missing signals"):
            st.json(summary["timing"])
    with st.expander("Signal availability and scoring components"):
        st.caption("Scores are heuristic. Partial windows and unavailable audio may change the result.")
        st.dataframe(timeline, hide_index=True)
        if not scores.empty:
            st.dataframe(scores, hide_index=True)
    if not timeline.empty:
        engagement_tab, environment_tab, participants_tab = st.tabs(
            ["Engagement", "Room audio", "Visible participants"],
            on_change="rerun",
        )
        if engagement_tab.open:
            with engagement_tab, st.container(border=True):
                st.caption(
                    "Class-level engagement by time window. This trend is not an individual score."
                )
                render_time_series(
                    timeline,
                    "class_engagement",
                    "Class engagement",
                    "Engagement (0–100)",
                    "Line chart of class engagement by minute. This is a class-level trend.",
                )
        if environment_tab.open:
            with environment_tab, st.container(border=True):
                audio_columns = st.columns(2)
                with audio_columns[0]:
                    render_time_series(
                        timeline,
                        "noise_db",
                        "Room noise",
                        "Noise level (dBFS)",
                        "Line chart of room-noise level in dBFS by minute.",
                    )
                with audio_columns[1]:
                    render_time_series(
                        timeline,
                        "speech_ratio",
                        "Speech activity",
                        "Speech ratio (0–1)",
                        "Line chart of speech activity ratio by minute.",
                    )
        if participants_tab.open:
            with participants_tab, st.container(border=True):
                render_time_series(
                    timeline,
                    "visible_tracks" if "visible_tracks" in timeline else "participants",
                    "Visible participants",
                    "Participant count",
                    "Line chart of visible participant count by minute.",
                )
    else:
        st.info("No engagement timeline is available for this session.")

if current_page == "instructor_notes":
    st.caption("Assistive, evidence-grounded prompts. Use your judgment and classroom context.")
    if not suggestions:
        st.info("No suggestions for this session.")
    else:
        for s in suggestions:
            with st.container(border=True):
                st.markdown(
                    f"**{s['type']} · {s['priority'].upper()} · {s['time_range']}**\n\n{s['suggestion']}"
                )
                st.caption("Why this suggestion was generated")
                st.write(s["why"])
                with st.expander("Observed evidence"):
                    st.json(s["evidence"], expanded=False)

if current_page == "learner_view":
    st.caption("Anonymous track summary, not linked to registered students. No grades, rankings, or peer comparisons.")
    ids = [s["participant_id"] for s in students]
    if ids:
        pid = st.selectbox("Select a participant", ids, key="learner_participant")
        s = next(x for x in students if x["participant_id"] == pid)
        summary_tab, trend_tab, reflections_tab = st.tabs(
            ["Summary", "Engagement trend", "Session reflections"],
            on_change="rerun",
        )
        if summary_tab.open:
            with summary_tab, st.container(border=True):
                attendance_columns = st.columns(2)
                attendance_columns[0].metric(
                    "Attendance status", s["attendance"]["status"].title()
                )
                attendance_columns[1].metric(
                    "Visible time",
                    f"{s['attendance']['presence_seconds']:.1f} s",
                    f"{s['attendance']['presence_percent']:.1f}% of session",
                )
                if s["engagement"]:
                    engagement_columns = st.columns(2)
                    engagement = s["engagement"]
                    engagement_columns[0].metric(
                        "Average engagement", engagement["average"]
                    )
                    engagement_columns[1].metric(
                        "Consistency", engagement["consistency"]
                    )
                else:
                    st.info("There was not enough visible time to calculate an engagement trend.")
        if trend_tab.open:
            with trend_tab, st.container(border=True):
                if s["engagement"]:
                    render_time_series(
                        pd.DataFrame(s["engagement"]["timeline"]),
                        "engagement",
                        "Personal engagement trend",
                        "Engagement (0–100)",
                        "Line chart of this participant's engagement trend by minute.",
                    )
                else:
                    st.info("There was not enough visible time to calculate an engagement trend.")
        if reflections_tab.open:
            with reflections_tab, st.container(border=True):
                if s["notes"]:
                    for note in s["notes"]:
                        st.markdown(f"- {note}")
                else:
                    st.info("No session reflections are available for this participant.")
    else:
        st.info("No individual analytics are available for this session.")
