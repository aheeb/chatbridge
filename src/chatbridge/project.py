"""Project detection: normalize the current working directory to a project root.

A "project" here is the directory an agent conversation belongs to. We resolve it
from (in order):
  1. explicit --project path
  2. CHATBRIDGE_PROJECT env var
  3. git root of the current working directory
  4. the current working directory itself
"""
from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


@dataclass(slots=True)
class Project:
    path: Path
    git_remote: Optional[str] = None

    @property
    def path_str(self) -> str:
        return str(self.path)

    @property
    def file_uri(self) -> str:
        return f"file://{self.path}"


def _find_git_root(start: Path) -> Optional[Path]:
    cur = start.resolve()
    for parent in [cur, *cur.parents]:
        if (parent / ".git").exists():
            return parent
    return None


def _git_remote_url(path: Path) -> Optional[str]:
    try:
        out = subprocess.run(
            ["git", "-C", str(path), "config", "--get", "remote.origin.url"],
            capture_output=True,
            text=True,
            check=False,
            timeout=2,
        )
        url = out.stdout.strip()
        return url or None
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None


def detect_project(explicit: Optional[str] = None) -> Project:
    if explicit:
        p = Path(explicit).expanduser().resolve()
    elif env := os.environ.get("CHATBRIDGE_PROJECT"):
        p = Path(env).expanduser().resolve()
    else:
        cwd = Path.cwd()
        git_root = _find_git_root(cwd)
        p = git_root if git_root else cwd.resolve()
    return Project(path=p, git_remote=_git_remote_url(p))
