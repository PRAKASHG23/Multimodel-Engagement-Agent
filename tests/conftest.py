import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from cryptography.fernet import Fernet


@pytest.fixture(autouse=True)
def temporary_key(monkeypatch):
    monkeypatch.setenv("ATTENDANCE_TEMPLATE_KEY", Fernet.generate_key().decode())
