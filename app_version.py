import os
import subprocess
from pathlib import Path

__version__ = "2.0.0"


def _try_git_describe() -> str | None:
    repo_root = Path(__file__).resolve().parent
    if not (repo_root / ".git").exists():
        return None

    try:
        completed = subprocess.run(
            ["git", "describe", "--tags", "--dirty", "--always"],
            cwd=str(repo_root),
            check=True,
            capture_output=True,
            text=True,
        )
        value = (completed.stdout or "").strip()
        return value or None
    except Exception:
        return None


def get_display_version() -> str:
    """
    Version shown in the UI.

    - Release build (PyInstaller single exe): set `__version__` during build, or set env `MSTG_GUI_VERSION`.
    - Dev run (with .git): falls back to `git describe --tags --dirty --always`.
    """
    env = (os.getenv("MSTG_GUI_VERSION") or "").strip()
    if env:
        return env

    # If __version__ is explicitly set (non-default), prefer it even in a git checkout.
    if __version__ and __version__ != "0.0.0":
        return __version__

    git_ver = _try_git_describe()
    if git_ver:
        return git_ver

    return __version__

