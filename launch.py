"""Portable host launcher: python launch.py [--check]."""
import os
from pathlib import Path
import subprocess
import sys


def interpreter(root, windows):
    return root / ".venv-local" / ("Scripts/python.exe" if windows else "bin/python")


def main():
    root = Path(__file__).resolve().parent
    python = interpreter(root, os.name == "nt")
    if not python.is_file():
        raise SystemExit("Create .venv-local with Python 3.11 or 3.12 first. See README.")
    os.chdir(root)
    mode = os.environ.get("ATTENDANCE_MODE", "demo").strip().casefold()
    if mode not in {"demo", "protected"}:
        raise SystemExit("ATTENDANCE_MODE must be 'demo' or 'protected'.")
    if mode == "demo":
        os.environ["ATTENDANCE_DEMO_MODE"] = "1"
        os.environ["ATTENDANCE_DATA_DIR"] = str(root / ".local-demo-data")
    else:
        os.environ.pop("ATTENDANCE_DEMO_MODE", None)
    subprocess.run([python, "-m", "pip", "check"], check=True)
    subprocess.run([python, "-m", "attendance_agent.doctor"], check=True)
    if sys.argv[1:] != ["--check"]:
        os.execv(str(python), [str(python), "-m", "streamlit", "run", "streamlit_app.py",
                               "--server.address", "127.0.0.1"])


if __name__ == "__main__":
    main()
