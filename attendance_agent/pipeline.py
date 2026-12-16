"""End-to-end pipeline: video + audio -> attendance, engagement, suggestions, analytics."""
from __future__ import annotations

import json
from hashlib import sha256
from uuid import uuid4
from .storage import publish
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

from .agent import MultimodalAgent
from .analytics import generate_student_analytics, generate_suggestions
from .audio import AudioAnalyzer, LiveAudioRecorder, extract_audio_from_video, load_audio
from .config import Config
from .vision import FaceTracker, compute_attendance, extract_window_features
from .vision.tracker import Observation


@dataclass
class SessionResult:
    attendance: list[dict]
    participant_scores: pd.DataFrame
    class_timeline: pd.DataFrame
    audio_windows: pd.DataFrame | None
    suggestions: list[dict]
    student_analytics: list[dict]
    summary: dict


class SessionPipeline:
    def __init__(self, cfg: Config | None = None, detector=None):
        self.cfg = cfg or Config()
        self._detector = detector          # injectable (tests / alternative detectors)

    @property
    def detector(self):
        if self._detector is None:
            from .vision import FaceDetector
            self._detector = FaceDetector(self.cfg)
        return self._detector

    # ------------------------------------------------------------------
    # Analysis stage (shared by live runs, recorded runs, demo and tests)
    # ------------------------------------------------------------------
    def analyse(self, observations: list[Observation], sample_dt: float, duration: float,
                audio: np.ndarray | None = None, session_start: datetime | None = None,
                *, audio_metrics=None, aggregates=None) -> SessionResult:
        cfg = self.cfg
        cfg.validate()
        session_start = session_start or datetime.now()
        duration = duration if duration > 0 else sample_dt

        if aggregates is None:
            attendance = compute_attendance(observations, sample_dt, duration, cfg, session_start)
            visual = extract_window_features(observations, sample_dt, duration, cfg)
        else:
            attendance, visual = aggregates
        audio_df = audio_metrics if audio_metrics is not None else AudioAnalyzer(cfg).analyze(audio, duration)
        scores, timeline = MultimodalAgent(cfg).fuse(visual, audio_df, duration)
        from collections import Counter
        visible = Counter(v["window"] for v in visual)
        timeline["visible_tracks"] = timeline["window"].map(visible)
        timeline["partial_window"] = timeline.t_end - timeline.t_start < cfg.window_seconds
        suggestions = generate_suggestions(timeline, cfg)
        students = generate_student_analytics(attendance, scores, cfg)

        valid = timeline["class_engagement"].dropna()
        summary = {
            "session_id": uuid4().hex,
            "source": "unspecified",
            "session_start": session_start.isoformat(timespec="seconds"),
            "duration_seconds": duration,
            "participants_detected": len(attendance),
            "participants_present": sum(a["status"] == "present" for a in attendance),
            "mean_class_engagement": round(float(valid.mean()), 1) if len(valid) else None,
            **AudioAnalyzer.session_metrics(audio_df),
            "privacy": "Anonymous report; no raw media. Named attendance and enrollment are separate.",
        }
        return SessionResult(attendance, scores, timeline, audio_df, suggestions, students, summary)

    # ------------------------------------------------------------------
    # Capture stage (Activity 2.1 + 3.1)
    # ------------------------------------------------------------------
    def run_video(self, source: str | int, audio_path: str | None = None, use_audio: bool = True,
                  show: bool = False, max_seconds: float | None = None) -> SessionResult:
        try:
            import cv2
        except ImportError as exc:
            raise RuntimeError(
                "OpenCV is required for video or camera analysis. Install the project "
                "dependencies with: pip install -r requirements.txt"
            ) from exc
        if show and hasattr(cv2, "currentUIFramework") and not cv2.currentUIFramework():
            raise RuntimeError("GUI preview unavailable. Use the Streamlit dashboard.")
        cfg = self.cfg
        live = isinstance(source, int)
        cap = cv2.VideoCapture(source)
        recorder = None
        try:
            if not cap.isOpened():
                raise RuntimeError("Cannot open video source. Check the media or camera permission.")
            cfg.validate()
            fps = cap.get(cv2.CAP_PROP_FPS) or 0.0
            if not 1 <= fps <= 240:
                fps = 30.0
            step = max(1, round(fps / cfg.process_fps))
            tracker = FaceTracker(cfg)
            if live and use_audio:
                recorder = LiveAudioRecorder(cfg.sample_rate)
                recorder.start()
            start_wall, session_start = time.monotonic(), datetime.now()
            idx, last_t = 0, 0.0
            while True:
                if not cap.grab():
                    if live or idx == 0:
                        raise RuntimeError("Video unavailable or camera disconnected.")
                    break
                t = (time.monotonic() - start_wall) if live else idx / fps
                if t >= 14400 or len(tracker.observations) >= 500000:
                    raise ValueError("Recording exceeds resource limits. Split it before analysis.")
                if max_seconds and t > max_seconds:
                    break
                if idx % step == 0 or live and (t - last_t) >= 1.0 / cfg.process_fps:
                    ok, frame = cap.retrieve()
                    if not ok:
                        raise RuntimeError("Unable to decode a sampled frame.")
                    dets = self.detector.detect(frame)
                    tracker.update(t, dets)
                    last_t = t
                    if show:
                        self._draw(frame, tracker, dets)
                        cv2.imshow("Attendance & Engagement (q to stop)", frame)
                        if cv2.waitKey(1) & 0xFF == ord("q"):
                            break
                idx += 1
        finally:
            try:
                cap.release()
            finally:
                captured_audio = recorder.stop() if recorder else None
            if show:
                cv2.destroyAllWindows()

        duration = (time.monotonic() - start_wall) if live else idx / fps
        audio = None
        if use_audio:
            if recorder is not None:
                audio = captured_audio
            elif audio_path:
                audio = load_audio(audio_path, cfg.sample_rate)
            elif not live:
                audio = extract_audio_from_video(source, cfg.sample_rate)
            if audio is None:
                print("[audio] no audio available; scoring from vision only")
        if audio is not None:
            audio = audio[: int(duration * cfg.sample_rate)] if duration > 0 else audio

        result = self.analyse(tracker.finalize(), tracker.sample_interval(), duration, audio, session_start)
        result.summary["source"] = "live-cli" if live else "recorded"
        return result

    @staticmethod
    def _draw(frame, tracker: FaceTracker, dets):
        import cv2

        recent = [o for o in tracker.observations[-len(dets):]] if dets else []
        for o in recent:
            x, y = int(o.cx - o.w / 2), int(o.cy - o.h / 2)
            cv2.rectangle(frame, (x, y), (int(x + o.w), int(y + o.h)), (0, 200, 0), 2)
            cv2.putText(frame, f"#{o.track_id} {o.pose}", (x, max(15, y - 6)),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 200, 0), 1)

    # ------------------------------------------------------------------
    # Output stage
    # ------------------------------------------------------------------
    def save(self, result: SessionResult, out_dir: str | Path) -> Path:
        return publish(self.bundle(result), out_dir)

    def bundle(self, result):
        key = result.summary["session_id"]
        def csv(frame):
            return frame.assign(session_id=key).to_csv(index=False, lineterminator="\n")

        scores = result.participant_scores.copy()
        if len(scores):
            scores["components"] = scores["components"].map(json.dumps)
        else:
            scores = pd.DataFrame(columns="window t_start t_end participant_id presence_fraction facing_ratio movement inactivity_ratio noise_db speech_ratio engagement level components reasons".split())
        attendance = pd.DataFrame(result.attendance, columns=[
            "participant_id", "first_seen_s", "last_seen_s", "first_seen", "last_seen",
            "presence_seconds", "presence_percent", "status"])
        files = {
            "attendance.csv": csv(attendance),
            "participant_engagement.csv": csv(scores),
            "class_timeline.csv": csv(result.class_timeline),
            "suggestions.json": json.dumps([dict(r, session_id=key) for r in result.suggestions], indent=2),
            "student_analytics.json": json.dumps([dict(r, session_id=key) for r in result.student_analytics], indent=2),
            "summary.json": json.dumps(result.summary, indent=2),
            "config_used.json": json.dumps(self.cfg.to_dict(), indent=2),
        }
        if result.audio_windows is not None:
            files["audio_metrics.csv"] = csv(result.audio_windows)
        files["manifest.json"] = json.dumps({
            "session_id": key, "source": result.summary["source"], "status": "complete",
            "modalities": (["synthetic-vision"] if result.summary["source"] == "synthetic" else ["video"]) + (["audio"] if result.audio_windows is not None else []),
            "artifacts": sorted(files),
            "sha256": {k: sha256(v.encode()).hexdigest() for k, v in files.items()},
        }, indent=2)
        return files
