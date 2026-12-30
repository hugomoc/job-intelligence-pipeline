"""Which code ran (J-07 addition, user approval, December 29, 2026).

The commit is read once when the app or a command starts, and again when a run starts. After a
``git pull`` without restarting the app the two differ, and the run may have used older code. A code file
that changed on disk after the start is named too. Only file names are ever written, never their content;
untracked files are only counted. When git gives no answer, the value is "unknown".
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
UNKNOWN = "unknown"
RESTART_WARNING = "The app was not restarted after an update. This run may have used older code."
_STARTUP: dict | None = None


def _git(*args) -> str | None:
    """git's answer, or None when there is none (no git, not a checkout, too slow)."""
    try:
        return subprocess.check_output(["git", "--no-optional-locks", "-C", str(REPO), *args],
                                       stderr=subprocess.DEVNULL, timeout=3).decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _commit() -> str:
    answer = _git("rev-parse", "HEAD")
    return answer.strip() if answer and answer.strip() else UNKNOWN


def _code_files() -> dict[str, float]:
    """The tracked Python files and their modification times."""
    answer = _git("ls-files", "*.py")
    times = {}
    for name in (answer or "").splitlines():
        path = Path(name) if os.path.isabs(name) else REPO / name
        try:
            times[name] = path.stat().st_mtime
        except OSError:
            continue
    return times


def startup() -> dict:
    """Once per process, when the app or a command starts."""
    global _STARTUP
    if _STARTUP is None:
        _STARTUP = dict(commit=_commit(), files=_code_files())
    return _STARTUP


def _status() -> tuple[list[str] | str, int | str]:
    """(modified tracked files by name, or "unknown"; untracked files counted, or "unknown")."""
    answer = _git("status", "--porcelain", "--untracked-files=normal")
    if answer is None:
        return UNKNOWN, UNKNOWN
    modified, untracked = [], 0
    for line in answer.splitlines():
        if not line.strip():
            continue
        if line.startswith("??"):
            untracked += 1
            continue
        name = line[3:].split(" -> ")[-1].strip().strip('"')
        if name:
            modified.append(name)
    return sorted(dict.fromkeys(modified)), untracked


def at_run_start() -> dict:
    """The code facts of a run, for its summary, its page and its zip."""
    first = startup()
    commit = _commit()
    modified, untracked = _status()
    changed = sorted(name for name, seen in _code_files().items()
                     if name in first["files"] and seen > first["files"][name] + 0.5)
    warnings = []
    if UNKNOWN not in (first["commit"], commit) and first["commit"] != commit:
        warnings.append(RESTART_WARNING)
    if changed:
        warnings.append("A code file changed on disk after the app started: "
                        + ", ".join(Path(name).name for name in changed) + ".")
    return dict(app_start_commit=first["commit"], run_start_commit=commit, modified=modified, untracked=untracked,
                changed_since_start=[Path(name).name for name in changed], warnings=warnings)


def lines(info: dict) -> list[str]:
    """The code facts in plain words."""
    commit = info.get("run_start_commit", UNKNOWN)
    found = [f"Code: commit {commit[:12] if commit != UNKNOWN else UNKNOWN} when the run started; commit "
             f"{str(info.get('app_start_commit', UNKNOWN))[:12]} when the app or command started."]
    found += list(info.get("warnings") or ())
    modified = info.get("modified", UNKNOWN)
    found.append("Modified tracked files: " + (UNKNOWN if modified == UNKNOWN else ", ".join(modified) or "none") + ".")
    found.append(f"Untracked files: {info.get('untracked', UNKNOWN)}.")
    return found
