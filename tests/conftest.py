import shutil
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def repo(tmp_path):
    """A plain directory holding the selftest fixture, standing in for a checkout."""
    (tmp_path / "selftest").mkdir()
    shutil.copyfile(ROOT / "selftest" / "words.txt", tmp_path / "selftest" / "words.txt")
    return tmp_path


@pytest.fixture(autouse=True)
def _no_runner_repository(monkeypatch):
    """GitHub Actions sets GITHUB_REPOSITORY to the repo whose workflow runs, and the backend
    prefers it to the checkout's origin. Tests name their own origin, so they must not depend on
    which repo runs them (test-pipelines' compat check runs them from test-pipelines)."""
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
