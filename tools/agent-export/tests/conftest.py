from pathlib import Path
from runpy import run_path

import pytest


@pytest.fixture(autouse=True)
def isolated_home(tmp_path_factory, monkeypatch):
    home = tmp_path_factory.mktemp("export-home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))


@pytest.fixture
def audit_logs():
    return run_path(str(Path(__file__).parents[1] / "dev/audit_agent_export.py"))["audit"]
