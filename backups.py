"""Git-backed snapshots of the economy database.

Every run commits the database twice: once before the bot opens it, so a run
that died without closing can still be rolled back, and once after it closes.
Snapshots go through SQLite's backup API, so the copy is consistent even while
the live file is in WAL mode.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import sqlite3
import subprocess
from datetime import datetime
from pathlib import Path

log = logging.getLogger("economy.backup")

SNAPSHOT_NAME = "economy.db"
AUTHOR_NAME = "Economy Bot Backup"
AUTHOR_EMAIL = "backup@localhost"


class BackupRepo:
    """Keeps a private git history of the database file."""

    def __init__(self, db_path: str, directory: str, remote: str = "", branch: str = "") -> None:
        self.db_path = db_path
        self.directory = Path(directory)
        self.remote = remote.strip()
        self.branch = branch.strip() or f"backup/{_host()}"

    @property
    def snapshot_path(self) -> Path:
        return self.directory / SNAPSHOT_NAME

    async def snapshot(self, label: str) -> None:
        """Commit the current database state; a backup problem never stops the bot."""
        try:
            committed = await asyncio.to_thread(self._snapshot, label)
        except Exception as exc:  # noqa: BLE001 - backing up must never raise
            log.warning("Database backup failed (%s): %s", label, exc)
            return
        if committed:
            log.info("Database backup committed: %s", label)

    def _snapshot(self, label: str) -> bool:
        if not os.path.exists(self.db_path):
            return False
        self._ensure_repo()
        self._copy()
        self._commit(label)
        self._push()
        return True

    def _ensure_repo(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        if not (self.directory / ".git").exists():
            self._git("init", "-q")
            self._git("symbolic-ref", "HEAD", f"refs/heads/{self.branch}")
            if self.remote:
                self._git("remote", "add", "origin", self.remote)
            return
        if self.remote and not self._git("remote").stdout.strip():
            self._git("remote", "add", "origin", self.remote)

    def _copy(self) -> None:
        source = sqlite3.connect(self.db_path)
        try:
            target = sqlite3.connect(self.snapshot_path)
            try:
                source.backup(target)
            finally:
                target.close()
        finally:
            source.close()

    def _commit(self, label: str) -> None:
        self._git("add", "--", SNAPSHOT_NAME)
        result = self._git(
            "-c",
            f"user.name={AUTHOR_NAME}",
            "-c",
            f"user.email={AUTHOR_EMAIL}",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            f"{label} {datetime.now().astimezone():%Y-%m-%d %H:%M:%S %Z}",
        )
        if result.returncode:
            log.warning("Could not commit the database backup: %s", _last_line(result.stderr))

    def _push(self) -> None:
        if not self.remote:
            return
        result = self._git("push", "-q", "-u", "origin", f"HEAD:refs/heads/{self.branch}")
        if result.returncode:
            log.warning("Backup kept locally, push to %s failed: %s", self.remote, _last_line(result.stderr))

    def _git(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=self.directory,
            capture_output=True,
            text=True,
            check=False,
        )


def _host() -> str:
    name = socket.gethostname().strip() or "device"
    safe = "".join(character if character.isalnum() or character in "-_." else "-" for character in name)
    return safe or "device"


def _last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else "no details"
