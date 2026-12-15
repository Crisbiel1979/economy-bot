"""Shared economy over git.

The database lives in a private repo. On startup a device compares its live
file with the repo's shared branch and keeps the copy that was saved last: a
device that was stopped cleanly picks up the other device's progress, a device
that crashed keeps its own. The older copy is never deleted - it stays in that
device's branch, so a wrong guess is always recoverable.

Snapshots go through SQLite's backup API, so WAL contents are included and a
half-written file can never be committed. Every git problem is only a warning:
sharing must never stop the bot.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import shutil
import socket
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("economy.backup")

SNAPSHOT_NAME = "economy.db"
PUSHED_FILE = ".last-push"
AUTHOR_NAME = "Economy Bot Backup"
AUTHOR_EMAIL = "backup@localhost"
GIT_TIMEOUT = 45


class BackupRepo:
    """Keeps a private git history of the database and shares the newest copy."""

    def __init__(
        self,
        db_path: str,
        directory: str,
        remote: str = "",
        branch: str = "",
        shared: str = "economy",
    ) -> None:
        self.db_path = db_path
        self.directory = Path(directory)
        self.remote = remote.strip()
        self.branch = branch.strip() or f"backup/{_host()}"
        self.shared = shared.strip() or "economy"
        self._fingerprint: str | None = None
        self._busy = asyncio.Lock()

    @property
    def snapshot_path(self) -> Path:
        return self.directory / SNAPSHOT_NAME

    @property
    def shared_ref(self) -> str:
        return f"origin/{self.shared}"

    @property
    def pushed_path(self) -> Path:
        return self.directory / PUSHED_FILE

    async def startup(self) -> None:
        """Load the shared economy, unless this device's copy is the newest one."""
        async with self._busy:
            try:
                await asyncio.to_thread(self._startup)
            except Exception as exc:  # noqa: BLE001 - sharing must never stop the bot
                log.warning("Could not load the shared economy: %s", exc)

    async def shutdown(self) -> None:
        """Save the final state and publish it."""
        async with self._busy:
            try:
                await asyncio.to_thread(self._save, "shutdown", True)
            except Exception as exc:  # noqa: BLE001 - backing up must never stop the bot
                log.warning("Could not save the economy on shutdown: %s", exc)

    async def autosave(self) -> None:
        """Publish mid-run progress so a crash costs minutes instead of a session."""
        async with self._busy:
            try:
                await asyncio.to_thread(self._save, "autosave", False)
            except Exception as exc:  # noqa: BLE001 - backing up must never stop the bot
                log.warning("Could not autosave the economy: %s", exc)

    def _startup(self) -> None:
        self._ensure_repo()
        local_time = _saved_at(self.db_path)
        if local_time is not None:
            self._copy()
            self._commit("startup")
            self._push_branch(self.branch)
        head = self._fetch_shared()
        if head is not None and self._shared_is_news(head, local_time):
            self._take_shared()
            self._commit("pulled the shared economy")
            log.info("Loaded the shared economy from %s", head[:8])
        elif local_time is not None:
            log.info("Kept this device's economy, saved %s", _stamp(local_time))
        if local_time is not None or head is not None:
            self._push()

    def _shared_is_news(self, head: str, local_time: float | None) -> bool:
        """True when the shared branch holds something this device has not seen."""
        if local_time is None:
            return True
        if self._last_pushed() == head:
            return False
        return self._remote_time() >= local_time

    def _last_pushed(self) -> str:
        try:
            return self.pushed_path.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def _save(self, label: str, force: bool) -> None:
        if not os.path.exists(self.db_path):
            return
        self._ensure_repo()
        self._copy()
        if not force and _fingerprint(self.snapshot_path) == self._fingerprint:
            return
        self._commit(label)
        self._push()

    def _ensure_repo(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        fresh = not (self.directory / ".git").exists()
        if fresh:
            self._git("init", "-q")
            self._git("symbolic-ref", "HEAD", f"refs/heads/{self.branch}")
        ignore = self.directory / ".gitignore"
        if not ignore.exists():
            ignore.write_text(f"{PUSHED_FILE}\n", encoding="utf-8")
        if self.remote and (fresh or not self._git("remote").stdout.strip()):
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

    def _take_shared(self) -> None:
        result = self._git("checkout", self.shared_ref, "--", SNAPSHOT_NAME)
        if result.returncode:
            raise RuntimeError(_last_line(result.stderr))
        self._install(self.snapshot_path)

    def _install(self, snapshot: Path) -> None:
        live = Path(self.db_path)
        live.parent.mkdir(parents=True, exist_ok=True)
        for suffix in ("-wal", "-shm"):
            Path(f"{live}{suffix}").unlink(missing_ok=True)
        incoming = live.with_name(f"{live.name}.incoming")
        shutil.copyfile(snapshot, incoming)
        os.replace(incoming, live)

    def _fetch_shared(self) -> str | None:
        if not self.remote:
            return None
        refspec = f"+refs/heads/{self.shared}:refs/remotes/{self.shared_ref}"
        if self._git("fetch", "-q", "origin", refspec).returncode:
            return None
        head = self._git("rev-parse", self.shared_ref).stdout.strip()
        return head or None

    def _remote_time(self) -> float:
        shown = self._git("log", "-1", "--format=%ct", self.shared_ref)
        try:
            return float(shown.stdout.strip())
        except ValueError:
            return 0.0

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
            f"{label} {datetime.now().astimezone():%Y-%m-%d %H:%M:%S %z}",
        )
        if result.returncode:
            log.warning("Could not commit the database backup: %s", _last_line(result.stderr))
            return
        self._fingerprint = _fingerprint(self.snapshot_path)

    def _push(self) -> None:
        if not self.remote:
            return
        if not self._push_refs(force=True, branches=(self.branch, self.shared)):
            return
        head = self._git("rev-parse", "HEAD").stdout.strip()
        self.pushed_path.write_text(head, encoding="utf-8")

    def _push_branch(self, branch: str) -> bool:
        return self._push_refs(force=False, branches=(branch,))

    def _push_refs(self, force: bool, branches: tuple[str, ...]) -> bool:
        if not self.remote:
            return False
        head = self._git("rev-parse", "HEAD").stdout.strip()
        refs = [f"{head}:refs/heads/{branch}" for branch in branches]
        args = ["push", "-q", "-u", "origin", *refs]
        if force:
            args.insert(1, "--force")
        result = self._git(*args)
        if result.returncode:
            log.warning(
                "Saved locally, but pushing %s to %s failed: %s",
                ", ".join(branches),
                self.remote,
                _last_line(result.stderr),
            )
            return False
        log.info("Published %s", ", ".join(branches))
        return True

    def _git(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=self.directory,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            text=True,
            check=False,
            env=self._git_env(),
            timeout=GIT_TIMEOUT,
        )

    def _git_env(self) -> dict[str, str]:
        """Never let git wait for a password: the bot would hang on startup."""
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        if self.remote.startswith(("git@", "ssh://")) and "GIT_SSH_COMMAND" not in os.environ:
            env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes"
        return env


def _saved_at(db_path: str) -> float | None:
    """When this device last wrote the live file, WAL included."""
    stamps = [
        os.path.getmtime(path)
        for path in (db_path, f"{db_path}-wal")
        if os.path.exists(path)
    ]
    return max(stamps) if stamps else None


def _stamp(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).astimezone().strftime(
        "%Y-%m-%d %H:%M:%S"
    )


def _fingerprint(path: Path) -> str:
    """What the data says, ignoring page headers that change on every copy."""
    digest = hashlib.sha256()
    weight = sqlite3.connect(path)
    try:
        for line in weight.iterdump():
            digest.update(line.encode("utf-8"))
    finally:
        weight.close()
    return digest.hexdigest()


def _host() -> str:
    name = socket.gethostname().strip() or "device"
    safe = "".join(character if character.isalnum() or character in "-_." else "-" for character in name)
    return safe or "device"


def _last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else "no details"
