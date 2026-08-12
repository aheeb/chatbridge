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

    def path_keys(self) -> list[str]:
        """Path spellings tools may have recorded for this checkout."""
        return project_path_keys(self.path)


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


def project_path_keys(path: Path) -> list[str]:
    """Unique filesystem spellings that identify the same project checkout.

    Tools persist the cwd they saw, not an inode. After a folder move or
    macOS iCloud Desktop-and-Documents remapping
    (``Documents/Documents - <Name>/foo`` ↔ ``Documents/foo``), exact
    string match against the current path misses the history. Include
    those aliases so adapters can query every spelling.
    """
    keys: list[str] = []

    def add(candidate: Path) -> None:
        text = str(candidate)
        if text and text not in keys:
            keys.append(text)

    raw = path.expanduser()
    add(raw)
    add(raw.resolve())
    for key in list(keys):
        add(Path(_icloud_documents_peer(key)))
    return keys


def path_matches_project(stored: Optional[str], project: Project) -> bool:
    """True when a tool-recorded path is this project (including aliases)."""
    if not stored:
        return False
    if stored in project.path_keys():
        return True
    try:
        return Path(stored).expanduser().resolve() == project.path.resolve()
    except OSError:
        return False


def _icloud_documents_peer(path_str: str) -> str:
    """Map between ``Documents/foo`` and ``Documents/Documents - <Name>/foo``.

    The reverse direction only invents a peer that already exists on disk.
    """
    parts = list(Path(path_str).parts)
    for i, part in enumerate(parts[:-1]):
        if part != "Documents":
            continue
        nxt = parts[i + 1]
        if nxt.startswith("Documents - "):
            return str(Path(*parts[: i + 1], *parts[i + 2 :]))
        docs = Path(*parts[: i + 1])
        if not docs.is_dir():
            break
        try:
            children = list(docs.iterdir())
        except OSError:
            break
        for child in children:
            if child.name.startswith("Documents - ") and child.is_dir():
                candidate = child.joinpath(*parts[i + 1 :])
                if candidate.exists():
                    return str(candidate)
        break
    return path_str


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
