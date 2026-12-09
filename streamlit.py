"""Streamlit deployment entry point.

This keeps the existing dashboard implementation in ``dashboard/app.py`` while
providing a root-level file that can be selected as the Streamlit Cloud app.
Run locally with::

    streamlit run streamlit.py
"""

from pathlib import Path
import runpy


if __name__ == "__main__":
    runpy.run_path(
        str(Path(__file__).resolve().parent / "dashboard" / "app.py"),
        run_name="__main__",
    )
