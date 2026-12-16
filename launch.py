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
    subprocess.run([python, "-m", "pip", "check"], check=True)
    subprocess.run([python, "-m", "attendance_agent.doctor"], check=True)
    if sys.argv[1:] != ["--check"]:
        os.execv(str(python), [str(python), "-m", "streamlit", "run", "streamlit_app.py",
                               "--server.address", "127.0.0.1"])


if __name__ == "__main__":
    main()
