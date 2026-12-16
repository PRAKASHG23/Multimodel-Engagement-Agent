"""Instructor controls. No raw media is published with reports."""
from datetime import datetime
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from uuid import uuid4

import pandas as pd
import streamlit as st

from attendance_agent.pipeline import SessionPipeline
from attendance_agent.audio import load_audio


def recorded(registry, root):
    registry.require()
    with st.form("recorded_upload", clear_on_submit=True):
        video = st.file_uploader("Classroom video", type=["mp4", "avi", "mov", "mkv"])
        audio = st.file_uploader("Separate audio (optional)", type=["wav", "flac", "ogg"])
        permission = st.checkbox("I have permission to analyze this media locally.")
        if not st.form_submit_button("Analyze recording"):
            return
    if not permission or not video or not video.size:
        st.error("Confirm consent and provide a readable video.")
        return
    progress = st.progress(0, text="Validating media")
    try:
        with TemporaryDirectory() as directory:
            def stage(upload):
                path = Path(directory) / ("input" + Path(upload.name).suffix.lower())
                path.write_bytes(upload.getvalue())
                return str(path)
            source = stage(video)
            separate = stage(audio) if audio else None
            if separate and load_audio(separate) is None:
                raise ValueError("Invalid audio")
            progress.progress(.25, text="Analyzing video and audio")
            pipe = SessionPipeline()
            result = pipe.run_video(source, audio_path=separate)
            progress.progress(.9, text="Saving anonymous results")
            folder = pipe.save(result, root / ("session_" + result.summary["session_id"]))
            st.session_state.pending_session = folder.name
    except Exception:
        st.error("Analysis failed. Check media format, file integrity and available storage.")
        return
    st.session_state.instructor_page = "home"
    st.query_params.clear()
    st.rerun()


def review_labels(table):
    display = table.copy()
    if "verification_status" in display:
        display.loc[display.verification_status != "verified", "status"] = "Pending review"
    return display


def named_attendance(registry, rows, registered):
    registry.require()
    if registered:
        with st.expander("Manual attendance · no camera"):
            if st.button("Create manual register"):
                now = datetime.now()
                registry.save_attendance_session(now, now, 1, {}, {}, {},
                    session_key=st.session_state.setdefault("manual_key", uuid4().hex))
                st.session_state.pop("manual_key")
                st.rerun()
            st.caption("New rows start unverified. Record each decision below with a reason.")
    history = registry.recent_attendance(limit=-1)
    if not history:
        return
    options = {r["session_key"]: r["session_started_at"] for r in history}
    if rows:
        options = {rows[0]["session_key"]: rows[0]["session_started_at"], **options}
    key = st.selectbox("Named attendance history", list(options),
                       key="named_" + (rows[0]["session_key"] if rows else "history"),
                       format_func=lambda k: f"{options[k]} · {k[:10]}")
    if not rows or key != rows[0]["session_key"]:
        st.caption("Independent history selection · not linked to the anonymous report below.")
    table = pd.DataFrame([r for r in history if r["session_key"] == key])
    events = registry.review_events(int(table.iloc[0].session_id))
    if events:
        st.warning("Capture interruptions or ambiguous observations require review.")
        st.dataframe(events, hide_index=True)
    st.caption("Absent filter includes pending absences. Only verified decisions are final.")
    search = st.text_input("Search name or enrollment").strip()
    if search:
        table = table[table.name.str.contains(search, case=False, regex=False) |
                      table.enrollment_number.str.contains(search, case=False, regex=False)]
    status = st.session_state.attendance_filter
    if status != "Everyone":
        table = table[table.status == status.lower()]
    table = review_labels(table)
    st.dataframe(table, hide_index=True)
    if table.empty:
        st.info("No matching records.")
        return
    safe = table.copy()
    for col in ("name", "institution", "enrollment_number"):
        safe[col] = safe[col].map(lambda v: "'" + v if v.lstrip().startswith(("=", "+", "-", "@")) else v)
    st.download_button("Export filtered named attendance", safe.to_csv(index=False).encode(),
                       f"{key}_attendance.csv", "text/csv")
    with st.form("adjust_" + key, clear_on_submit=True):
        row = st.selectbox("Review student", table.to_dict("records"),
                           format_func=lambda r: r["enrollment_number"])
        decision = st.radio("Decision", ["present", "absent"], horizontal=True)
        reason = st.text_input("Reason for manual decision")
        if st.form_submit_button("Save reviewed decision"):
            try:
                registry.correct(row["session_id"], row["student_id"], decision, reason)
                st.rerun()
            except (ValueError, sqlite3.Error):
                st.error("Provide a reason and check that the record still exists.")


def load_saved(folder):
    from hashlib import sha256
    from attendance_agent.storage import ARTIFACTS
    if folder.is_symlink() or any((folder / name).is_symlink() for name in ARTIFACTS):
        raise ValueError("Report links are not supported.")
    def rd(name, columns):
        try:
            df = pd.read_csv(folder / name)
        except (FileNotFoundError, pd.errors.EmptyDataError):
            return pd.DataFrame(columns=columns)
        return df if set(columns) <= set(df.columns) else pd.DataFrame(columns=columns)

    def js(name, default):
        path = folder / name
        return json.loads(path.read_text(encoding="utf8")) if path.exists() else default

    summary = js("summary.json", {})
    manifest = js("manifest.json", {})
    if any(name not in ARTIFACTS for name in manifest.get("artifacts", [])):
        raise ValueError("Unexpected report filename.")
    for name, digest in manifest.get("sha256", {}).items():
        if name not in ARTIFACTS or ((folder / name).exists() and sha256((folder / name).read_bytes()).hexdigest() != digest):
            raise ValueError("Report checksum mismatch.")
    summary.setdefault("source", "Legacy · provenance unknown")
    summary["status"] = manifest.get("status", "Legacy or incomplete")
    if any(not (folder / name).is_file() for name in manifest.get("artifacts", [])):
        summary["status"] = "Incomplete"
    for field in ("duration_seconds", "participants_present", "participants_detected"):
        summary.setdefault(field, 0)
    return (rd("attendance.csv", "participant_id status presence_seconds presence_percent first_seen last_seen".split()),
            rd("class_timeline.csv", "t_start class_engagement participants".split()),
            rd("participant_engagement.csv", ["participant_id", "engagement"]),
            js("suggestions.json", []), js("student_analytics.json", []), summary)
