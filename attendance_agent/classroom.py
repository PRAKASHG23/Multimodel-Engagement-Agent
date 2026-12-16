"""Single camera owner; no mapping from anonymous tracks to named attendance."""
from collections import deque
from dataclasses import replace
from datetime import timedelta
from threading import Lock
from .vision import extract_window_features
from pathlib import Path
import time
from uuid import uuid4

import numpy as np
import pandas as pd

from .audio import AudioAnalyzer, LiveAudioRecorder
from .storage import publish
from .pipeline import SessionPipeline
from .registry import run_camera_attendance
from .vision import FaceTracker


class Classroom:
    def __init__(self, registry, output, microphone=False, update=None, detector=None):
        registry.require()
        self.registry, self.output = registry, Path(output)
        self.cfg = registry.cfg
        self.id = uuid4().hex
        self.pipeline = SessionPipeline(self.cfg, detector)
        self.tracker = FaceTracker(self.cfg)
        self.mic = LiveAudioRecorder(self.cfg.sample_rate) if microphone else None
        self.update = update or (lambda **changes: None)
        self.blocks = deque(maxlen=2048)
        self.metrics = []
        self.next_window = 0
        self.trend = deque(maxlen=12)
        self.visual = []
        self.tracks = {}
        self.diagnostics = []
        self.audio_lock = Lock()
        self.lost = self.late = self.drift = self.overruns = 0
        self.watermark = 0
        self.last_stop = None
        self.max_error = 0
        self.last_frame = None
        self.dropped_frames = 0
        self._started = False
        self.result = None

    def run(self, **settings):
        return run_camera_attendance(self.registry, coordinator=self, **settings)

    def begin(self):
        if self._started:
            raise RuntimeError("Session already started.")
        self._started = True
        if not .1 <= self.cfg.window_seconds <= 120:
            raise ValueError("Live windows must be between 0.1 and 120 seconds.")
        self.roster = {row["id"] for row in self.registry.list_students()}
        if self.mic:
            self.mic.sink = self._audio
        self.start = time.monotonic()
        try:
            enabled = self.mic and self.mic.start()
            self.update(mic_status="Capturing" if enabled else "Unavailable" if self.mic else "Off")
        except BaseException:
            self.close()
            raise

    def _audio(self, data, end, lost):
        sr = self.cfg.sample_rate
        stop = round((end - self.start) * sr)
        with self.audio_lock:
            if lost or not len(data) or len(data) > sr * 120:
                self.lost += 1
                return
            if stop <= self.watermark or self.last_stop is not None and stop <= self.last_stop:
                self.late += 1
                return
            if self.last_stop is not None:
                deviation = abs(stop - len(data) - self.last_stop) / sr
                self.max_error = max(self.max_error, deviation)
                if deviation > .1:
                    self.drift += 1
            self.last_stop = stop
            if len(self.blocks) == self.blocks.maxlen:
                self.overruns += 1
            self.blocks.append((stop, data))

    def close(self):
        if self.mic:
            self.mic.stop()

    def _window(self, end):
        # Use callback end times, never fill a missing interval with artificial silence.
        sr = self.cfg.sample_rate
        start = self.next_window * self.cfg.window_seconds
        lo, hi = round(start * sr), round(end * sr)
        sound = None
        coverage = 0.
        if self.mic and hi > lo:
            wave = np.full(hi - lo, np.nan, dtype=np.float32)
            with self.audio_lock:
                self.watermark = hi
                while self.blocks:
                    stop, chunk = self.blocks[0]
                    begin = stop - len(chunk)
                    left, right = max(begin, lo), min(stop, hi)
                    if left < right:
                        wave[left-lo:right-lo] = chunk[left-begin:right-begin]
                    if stop > hi:
                        break
                    self.blocks.popleft()
            valid = wave[np.isfinite(wave)]
            coverage = len(valid) / len(wave)
            if coverage >= .8:
                sound = valid
        metrics = AudioAnalyzer(self.cfg).analyze(sound, end-start)
        if metrics is not None:
            self.metrics.append(dict(metrics.iloc[0].to_dict(), window=self.next_window,
                                     t_start=start, t_end=end))
        self.diagnostics.append(round(coverage, 4))
        self.next_window += 1
        return sound

    def _aggregate(self, end):
        start = self.next_window * self.cfg.window_seconds
        sound = self._window(end)
        dt = min(self.tracker.sample_interval(), 2 / self.cfg.process_fps)
        local = [replace(o, t=o.t - start) for o in self.tracker.observations]
        for o in self.tracker.observations:
            pid = f"P{o.track_id}"
            if pid not in self.tracks:
                self.tracks[pid] = [o.t, o.t, 1, dt]
            else:
                row = self.tracks[pid]
                gap = o.t - row[1]
                row[3] += gap if gap <= self.cfg.occlusion_tolerance_s else dt
                row[1] = o.t
                row[2] += 1
        features = extract_window_features(local, dt, end-start, self.cfg)
        for item in features:
            self.visual.append(dict(item, window=self.next_window-1, t_start=start, t_end=end))
        self.tracker.observations.clear()
        self.tracker.frame_times[:] = self.tracker.frame_times[-2:]
        if len(self.visual) > 100000 or len(self.tracks) > 10000:
            raise ValueError("Split this session to limit report size.")
        return local, dt, sound

    def observe(self, elapsed, frame):
        if elapsed > 14400 or (self.last_frame is not None and elapsed < self.last_frame):
            raise ValueError("Invalid classroom clock or duration.")
        if self.last_frame is not None and elapsed-self.last_frame > 2 / self.cfg.process_fps:
            self.dropped_frames += 1
        self.last_frame = elapsed
        while elapsed >= (self.next_window + 1) * self.cfg.window_seconds:
            end = (self.next_window + 1) * self.cfg.window_seconds
            local, dt, sound = self._aggregate(end)
            preview = self.pipeline.analyse(local, dt, self.cfg.window_seconds, sound)
            self.trend.append(preview.summary["mean_class_engagement"])
            self.update(trend=list(self.trend), activity=preview.summary["mean_class_engagement"],
                        audio_activity=preview.class_timeline.iloc[0].audio_activity,
                        advisory=preview.suggestions[:1])
        self.tracker.update(elapsed, self.pipeline.detector.detect(frame))

    def finish(self, started, ended, threshold, presence, first, last, verified_student_ids, events=()):
        self.update(processing=True)
        duration = (ended-started).total_seconds()
        while self.next_window * self.cfg.window_seconds < duration:
            self._aggregate(min(duration, (self.next_window+1)*self.cfg.window_seconds))
        self.blocks.clear()
        attendance = []
        for pid, (first_t, last_t, hits, seconds) in self.tracks.items():
            if hits < self.cfg.min_track_hits:
                continue
            seconds = min(duration, seconds)
            attendance.append(dict(participant_id=pid, first_seen_s=first_t, last_seen_s=last_t,
                first_seen=(started+timedelta(seconds=first_t)).isoformat(timespec="seconds"),
                last_seen=(started+timedelta(seconds=last_t)).isoformat(timespec="seconds"),
                presence_seconds=round(seconds, 3), presence_percent=round(100*seconds/duration, 1),
                status="present" if seconds >= self.cfg.min_presence_seconds else "absent"))
        keep = {r["participant_id"] for r in attendance}
        visual = [row for row in self.visual if row["participant_id"] in keep]
        self.result = self.pipeline.analyse(
            [], 1/self.cfg.process_fps, duration, session_start=started, aggregates=(attendance, visual),
            audio_metrics=pd.DataFrame(self.metrics) if self.metrics else None)
        timeline = self.result.class_timeline
        timeline["audio_coverage"] = [self.diagnostics[i] if i < len(self.diagnostics) else 0.
                                      for i in timeline.window]
        self.result.summary["timing"] = dict(
            missing_audio_blocks=self.lost, late_blocks=self.late, buffer_overruns=self.overruns,
            discontinuities=self.drift, max_clock_gap_s=round(self.max_error, 4),
            missing_audio_windows=int((timeline.audio_activity == "no_audio").sum()),
            video_gaps=self.dropped_frames)
        self.result.summary.update(session_id=self.id, source="live", ended_at=ended.isoformat(),
                                   duration_seconds=duration, attendance_threshold_seconds=threshold,
                                   microphone_requested=self.mic is not None)
        files = self.pipeline.bundle(self.result)
        rows = self.registry.save_attendance_session(
            started, ended, threshold, presence, first, last, verified_student_ids,
            session_key=self.id, files=files, roster=self.roster, events=events)
        try:
            publish(files, self.output / ("session_" + self.id))
        except OSError:
            self.update(publication_pending=True)
        self.update(session_key=self.id)
        return rows
