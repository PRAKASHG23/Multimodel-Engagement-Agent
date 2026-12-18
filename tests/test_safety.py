from datetime import datetime, timedelta
from unittest.mock import Mock
import math

import numpy as np
import pandas as pd
import pytest

from attendance_agent.config import Config
from attendance_agent.pipeline import SessionPipeline
from attendance_agent.registry import StudentRegistry
from attendance_agent.vision import FaceDetector
from attendance_agent.audio import LiveAudioRecorder
from attendance_agent.agent import EngagementScorer


@pytest.mark.parametrize("setting", [
    dict(process_fps=0), dict(window_seconds=0), dict(sample_rate=-1),
    dict(occlusion_tolerance_s=-1), dict(min_presence_seconds=math.nan),
    dict(quiet_db=-20), dict(high_engagement=39), dict(target_speech_ratio=0),
    dict(weights_visual_only={"presence": 2, "attention": -1, "activity": 0}),
    dict(weights_with_audio={}), dict(weights_visual_only=dict.fromkeys(
        ["presence", "activity", "attention"], 0)),
])
def test_bad_settings(setting):
    with pytest.raises(ValueError):
        Config(**setting)


def test_invalid_frame_and_empty_headers(tmp_path):
    with pytest.raises(ValueError):
        FaceDetector(Config()).detect(np.zeros((0, 0, 3), np.uint8))
    pipe = SessionPipeline()
    pipe.save(pipe.analyse([], .2, 3), tmp_path / "empty")
    for name in ("attendance", "participant_engagement"):
        assert "participant_id" in pd.read_csv(tmp_path / "empty" / (name + ".csv"))


def test_mutated_weights():
    cfg = Config()
    scorer = EngagementScorer(cfg)
    cfg.weights_visual_only["attention"] = -1
    with pytest.raises(ValueError):
        scorer.score(dict(presence_fraction=1, facing_ratio=0, movement=0, inactivity_ratio=1), None)


def test_camera_exception_closes_both(monkeypatch):
    cam = Mock()
    cam.get.return_value = 30
    cam.grab.side_effect = RuntimeError("lost")
    stream = Mock()
    monkeypatch.setattr("cv2.VideoCapture", lambda _: cam)
    monkeypatch.setattr("sounddevice.InputStream", lambda **kw: stream)
    with pytest.raises(RuntimeError):
        SessionPipeline().run_video(0)
    cam.release.assert_called_once()
    stream.close.assert_called_once()


def test_stream_start_failure(monkeypatch):
    stream = Mock()
    stream.start.side_effect = OSError()
    monkeypatch.setattr("sounddevice.InputStream", lambda **kw: stream)
    mic = LiveAudioRecorder()
    assert not mic.start()
    assert mic.stop() is None
    stream.close.assert_called_once()



def test_cli_headless_and_bad_video(tmp_path, capsys):
    from attendance_agent.main import main
    assert main(["--show", "--camera", "0"]) == 2
    assert main(["--video", str(tmp_path / "missing.avi")]) == 2
    bad = tmp_path / "bad.mp4"
    bad.write_bytes(b"broken")
    with pytest.raises(RuntimeError):
        SessionPipeline().run_video(str(bad))


def test_invalid_image_and_missing_mic(monkeypatch):
    from attendance_agent.registry import _prepare_face
    for data in (b"", b"broken"):
        with pytest.raises(ValueError):
            _prepare_face(data, Config())
    monkeypatch.setattr("sounddevice.InputStream", Mock(side_effect=OSError))
    assert not LiveAudioRecorder().start()


def test_config_load_and_cli(tmp_path):
    import json
    from attendance_agent.main import main
    settings = tmp_path / "settings.json"
    settings.write_text('{"bogus": 1}')
    with pytest.raises(ValueError):
        Config.load(settings)
    settings.write_text('{"window_seconds": 0}')
    with pytest.raises(ValueError):
        Config.load(settings)
    assert main(["--demo", "--no-audio", "--out", str(tmp_path)]) == 0
    files = next(tmp_path.glob("session_*"))
    assert json.loads((files / "manifest.json").read_text())["source"] == "synthetic"


def test_bootstrap_and_host_backup(tmp_path, monkeypatch):
    from attendance_agent import admin
    monkeypatch.setenv("ATTENDANCE_DATA_DIR", str(tmp_path / "new"))
    answers = iter(["Host User", "host"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr(admin, "getpass", lambda _: "synthetic-passphrase")
    monkeypatch.setattr("sys.argv", ["admin", "init"])
    admin.main()
    archive = str(tmp_path / "backup")
    monkeypatch.setattr("sys.argv", ["admin", "backup", archive])
    admin.main()
    monkeypatch.setenv("ATTENDANCE_DATA_DIR", str(tmp_path / "restore"))
    monkeypatch.setattr("sys.argv", ["admin", "restore", archive])
    admin.main()
    assert StudentRegistry(tmp_path / "restore/student_registry.sqlite3").has_instructor_accounts()


def test_audio_conversion_flux_and_failed_read(tmp_path, monkeypatch):
    import soundfile as sf
    from attendance_agent.audio import load_audio, AudioAnalyzer
    wav = tmp_path / "signal.wav"
    assert load_audio(wav) is None
    sf.write(wav, np.zeros((8000, 2)), 8000)
    y = load_audio(wav)
    assert y.shape == (16000,)
    assert AudioAnalyzer(Config()).analyze(y, 1).spectral_flux.iloc[0] == 0
    stream = Mock()
    monkeypatch.setattr("sounddevice.InputStream", lambda **kw: stream)
    mic = LiveAudioRecorder()
    assert mic.start()
    mic._cb(y[:,None], len(y), None, None)
    assert len(mic.stop()) == 16000
    stream.close.assert_called_once()


def test_haar_drawn_pair(tmp_path):
    import cv2
    from attendance_agent.registry import _prepare_face
    img = np.full((256,256,3), 240, np.uint8)
    det = FaceDetector(Config())
    for i in range(320):
        img[:] = 80+i%160
        cv2.ellipse(img,(128,125),(87,105),0,0,360,(170,)*3,-1)
        for x in (92,164):
            cv2.ellipse(img,(x,99),(19,9+i%5),0,0,360,(245,)*3,-1)
            cv2.circle(img,(x,99),7+i%4,(25,)*3,-1)
            cv2.line(img,(x-19,80),(x+19,77),(55,)*3,4)
        cv2.line(img,(128,110),(120,144),(105,)*3,3)
        cv2.line(img,(120,144),(139,144),(90,)*3,3)
        cv2.ellipse(img,(128,164),(32,10+i%15),0,0,180,(40,)*3,5)
        img=cv2.GaussianBlur(img,(9,9),2)
        if len(det.detect(img))==1 and len(det.detect(np.hstack([img,img])))==2:
            break
    assert len(det.detect(np.hstack([img,img]))) == 2
    assert _prepare_face(cv2.imencode(".png",img)[1].tobytes(),Config()).shape == (160,160)


def test_overlap_suppression_and_profile():
    detector = FaceDetector(Config())
    detector.frontal = Mock()
    detector.profile = Mock()
    detector.frontal.detectMultiScale.return_value = [(10,10,40,40),(11,11,40,40)]
    detector.profile.detectMultiScale.return_value = [(10,10,40,40)]
    found = detector.detect(np.zeros((100,200,3), np.uint8))
    assert [det.pose for det in found] == ["frontal","profile"]


def test_missing_configuration_key_and_cipher(monkeypatch):
    from attendance_agent.access import cipher
    monkeypatch.delenv("ATTENDANCE_TEMPLATE_KEY")
    monkeypatch.delenv("ATTENDANCE_DEMO_MODE", raising=False)
    with pytest.raises(ValueError):
        cipher()
    with pytest.raises(ValueError):
        Config(weights_visual_only={"presence": 1})


def test_demo_cipher_creates_and_reuses_private_local_key(tmp_path, monkeypatch):
    import os
    from attendance_agent.access import cipher
    from attendance_agent import registry as registry_module

    monkeypatch.delenv("ATTENDANCE_TEMPLATE_KEY", raising=False)
    monkeypatch.setenv("ATTENDANCE_DEMO_MODE", "1")
    monkeypatch.setenv("ATTENDANCE_DATA_DIR", str(tmp_path / "disposable-demo"))
    monkeypatch.setattr(
        registry_module, "_prepare_face", lambda photo, cfg: np.full((160, 160), 127, np.uint8)
    )
    first = cipher()
    encrypted = first.encrypt(b"demo-only-template")
    second = cipher()

    assert second.decrypt(encrypted) == b"demo-only-template"
    key_path = tmp_path / "disposable-demo" / ".demo-template-key"
    assert key_path.is_file()
    if os.name == "posix":
        assert key_path.stat().st_mode & 0o777 == 0o600

    registry = StudentRegistry(key_path.parent / "student_registry.sqlite3")
    registry.register_student("Disposable", "Demo", "DEMO-1", b"photo", consent=True)
    with registry._connection() as db:
        template = db.execute("SELECT face_template FROM students").fetchone()[0]
    assert second.decrypt(template)


def test_recorded_separate_audio_and_advice(tmp_path):
    import soundfile as sf
    from tests.test_pipeline import _make_video, SquareDetector
    from attendance_agent.analytics import generate_suggestions
    video = _make_video(tmp_path / "class.mp4", with_audio=False)
    wav = tmp_path / "audio.wav"
    sf.write(wav, np.zeros((8000, 2)), 8000)
    result = SessionPipeline(detector=SquareDetector()).run_video(str(video), str(wav))
    assert result.summary["source"] == "recorded"
    assert list(result.class_timeline.audio_activity) == ["silent", "no_audio"]
    assert len(result.student_analytics) == 2 and result.suggestions
    timeline = result.class_timeline.copy()
    timeline.speech_ratio = 0
    recs = generate_suggestions(timeline, Config(low_speech_windows=2))
    assert any(x["type"] == "low_interaction" and x["evidence"] for x in recs)


def test_bundled_ffmpeg_fallback(tmp_path, monkeypatch):
    from attendance_agent.audio import extract_audio_from_video
    monkeypatch.setattr("attendance_agent.audio.extraction.shutil.which", lambda _: None)
    assert extract_audio_from_video(tmp_path / "missing.avi") is None
