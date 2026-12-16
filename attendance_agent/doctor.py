"""Offline diagnostics: no device capture or credential output."""
from importlib.metadata import distributions
import shutil
import sys


def check(names, version):
    variants = {name.lower() for name in names if name.lower().startswith("opencv-")}
    if variants != {"opencv-contrib-python-headless"}:
        raise SystemExit("Install only opencv-contrib-python-headless in a clean environment.")
    if version not in ((3, 11), (3, 12)):
        raise SystemExit("Use Python 3.11 or 3.12.")


def main():
    check((d.name for d in distributions()), sys.version_info[:2])
    import cv2
    import numpy
    import pandas
    import pyarrow
    import scipy
    import streamlit
    cv2.face.LBPHFaceRecognizer_create()
    for mod in (cv2, numpy, pandas, pyarrow, scipy, streamlit):
        print(mod.__name__, mod.__version__)
    try:
        import sounddevice
        print("PortAudio:", sounddevice.get_portaudio_version()[1])
    except Exception:
        # A headless host can raise sounddevice.PortAudioError during import,
        # before the optional module (and its exception class) is available.
        print("Microphone unavailable; visual-only operation supported.")
    try:
        from imageio_ffmpeg import get_ffmpeg_exe
        print("FFmpeg:", "PATH" if shutil.which("ffmpeg") else "bundled" if get_ffmpeg_exe() else "missing")
    except (ImportError, RuntimeError):
        print("FFmpeg unavailable; supply a separate WAV.")


if __name__ == "__main__":
    main()
