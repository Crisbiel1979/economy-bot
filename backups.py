"""A private git history of the economy, plus a crash marker.

Every run keeps a copy of the database in the backup folder: written when the
bot starts and refreshed while it runs. A clean shutdown publishes that copy to
the private repo and then deletes it, so the file is still there on the next
start exactly when the last run never got to publish - a crash, or a push that
failed. That leftover copy holds the newest economy, so it is restored (with a
warning) instead of being replaced by the shared one.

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
SHARED_BRANCH = "economy"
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
        shared: str = SHARED_BRANCH,
    ) -> None:
        self.db_path = db_path
        self.directory = Path(directory)
        self.remote = remote.strip()
        self.branch = branch.strip() or f"backup/{_host()}"
        self.shared = shared.strip() or SHARED_BRANCH
        self.recovered_at: str | None = None
        self._fingerprint: str | None = None
        self._busy = asyncio.Lock()

    @property
    def snapshot_path(self) -> Path:
        return self.directory / SNAPSHOT_NAME

    @property
    def shared_ref(self) -> str:
        return f"origin/{self.shared}"

    @property
    def has_backup(self) -> bool:
        """True when the last run never got to publish its economy."""
        return self.snapshot_path.exists()

    async def startup(self) -> None:
        """Recover a leftover backup, load the shared economy, then keep our own."""
        async with self._busy:
            try:
                await asyncio.to_thread(self._startup)
            except Exception as exc:  # noqa: BLE001 - sharing must never stop the bot
                log.warning("Could not prepare the economy backup: %s", exc)

    async def shutdown(self) -> None:
        """Publish the final state, then clear the crash marker."""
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
        if self.has_backup:
            self._recover()
            return
        self._save_snapshot("startup")
        if self._take_shared():
            self._commit("loaded the shared economy")
            log.info("Loaded the shared economy from GitHub")

    def _recover(self) -> None:
        self.recovered_at = _stamp(os.path.getmtime(self.snapshot_path))
        self._install(self.snapshot_path)
        self._commit("restored the backup from the last run")
        log.warning(
            "The last run never published its economy; restored the backup saved %s",
            self.recovered_at,
        )

    def _save(self, label: str, force: bool) -> None:
        self._ensure_repo()
        if not self._copy():
            log.warning("Could not read %s, so it was not backed up", self.db_path)
            return
        if not force and _fingerprint(self.snapshot_path) == self._fingerprint:
            return
        self._commit(label)
        published = self._push()
        if label != "shutdown":
            return
        if published or not self.remote:
            self.snapshot_path.unlink(missing_ok=True)
        if not self.remote:
            log.info("The economy is saved locally; set BACKUP_GIT_REMOTE to publish it")
        elif published:
            log.info("The economy is published and the local backup was cleared")
        else:
            log.warning("The economy is not published; the backup stays for the next start")

    def _save_snapshot(self, label: str) -> bool:
        if not self._copy():
            return False
        self._commit(label)
        return True

    def _ensure_repo(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        if (self.directory / ".git").exists():
            if self.remote and not self._git("remote").stdout.strip():
                self._git("remote", "add", "origin", self.remote)
            return
        self._git("init", "-q")
        self._git("symbolic-ref", "HEAD", f"refs/heads/{self.branch}")
        if self.remote:
            self._git("remote", "add", "origin", self.remote)

    def _copy(self) -> bool:
        if not os.path.exists(self.db_path):
            return False
        source = sqlite3.connect(self.db_path)
        try:
            target = sqlite3.connect(self.snapshot_path)
            try:
                source.backup(target)
            finally:
                target.close()
        finally:
            source.close()
        return True

    def _take_shared(self) -> bool:
        if not self.remote:
            return False
        refspec = f"+refs/heads/{self.shared}:refs/remotes/{self.shared_ref}"
        fetched = self._git("fetch", "-q", "origin", refspec)
        if fetched.returncode:
            if "couldn't find remote ref" not in fetched.stderr:
                log.warning(
                    "Could not fetch the shared economy: %s", _last_line(fetched.stderr)
                )
            return False
        checkout = self._git("checkout", self.shared_ref, "--", SNAPSHOT_NAME)
        if checkout.returncode:
            log.warning("Could not load the shared economy: %s", _last_line(checkout.stderr))
            return False
        self._install(self.snapshot_path)
        return True

    def _install(self, snapshot: Path) -> None:
        live = Path(self.db_path)
        live.parent.mkdir(parents=True, exist_ok=True)
        for suffix in ("-wal", "-shm"):
            Path(f"{live}{suffix}").unlink(missing_ok=True)
        incoming = live.with_name(f"{live.name}.incoming")
        shutil.copyfile(snapshot, incoming)
        os.replace(incoming, live)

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

    def _push(self) -> bool:
        if not self.remote:
            return False
        return self._push_refs(force=True, branches=(self.branch, self.shared))

    def _push_refs(self, force: bool, branches: tuple[str, ...]) -> bool:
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
