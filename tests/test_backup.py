"""Tests for the git-backed economy: backups, crash recovery, and sharing."""

import asyncio
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import backups
import config
from database import Database


async def run(*command: str, cwd: Path | None = None) -> str:
    result = await asyncio.to_thread(
        subprocess.run,
        list(command),
        cwd=cwd,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        text=True,
    )
    if result.returncode:
        raise AssertionError(result.stderr)
    return result.stdout


async def git(directory: Path, *args: str) -> str:
    return (await run("git", *args, cwd=directory)).strip()


async def git_bytes(directory: Path, *args: str) -> bytes:
    result = await asyncio.to_thread(
        subprocess.run, ["git", *args], cwd=directory, capture_output=True
    )
    if result.returncode:
        raise AssertionError(result.stderr.decode("utf-8", "replace"))
    return result.stdout


async def commits(directory: Path) -> list[str]:
    return (await git(directory, "log", "--format=%s")).splitlines()


def _cash(path: Path, user_id: int = 10) -> int:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT cash FROM users WHERE user_id = ?", (user_id,)).fetchone()[0]
    finally:
        conn.close()


class BackupRepoTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "live.db"
        self.db = Database(str(self.db_path))
        await self.db.connect()
        await self.db.adjust(10, cash=0)
        self.repo = backups.BackupRepo(str(self.db_path), str(self.root / "backups"))

    async def asyncTearDown(self):
        await self.db.close()
        self._tmp.cleanup()

    async def test_startup_keeps_a_backup_of_the_database(self):
        await self.repo.startup()

        self.assertTrue(self.repo.has_backup)
        self.assertTrue((await commits(self.repo.directory))[0].startswith("startup"))
        self.assertEqual(_cash(self.repo.snapshot_path), config.STARTING_CASH)

    async def test_a_clean_shutdown_without_a_remote_clears_the_backup(self):
        await self.repo.startup()
        await self.db.adjust(10, cash=250)
        await self.db.close()

        with self.assertLogs("economy.backup", level="INFO") as captured:
            await self.repo.shutdown()

        self.assertFalse(self.repo.has_backup)
        self.assertIn("set BACKUP_GIT_REMOTE", "\n".join(captured.output))
        self.assertTrue((await commits(self.repo.directory))[0].startswith("shutdown"))
        stored = await git_bytes(self.repo.directory, "show", f"HEAD:{backups.SNAPSHOT_NAME}")
        kept = self.root / "kept.db"
        kept.write_bytes(stored)
        self.assertEqual(_cash(kept), config.STARTING_CASH + 250)

    async def test_a_shutdown_that_cannot_publish_keeps_the_backup(self):
        repo = backups.BackupRepo(
            str(self.db_path),
            str(self.root / "offline"),
            remote=str(self.root / "does-not-exist"),
        )
        await repo.startup()
        await self.db.close()

        with self.assertLogs("economy.backup", level="WARNING") as captured:
            await repo.shutdown()

        self.assertTrue(repo.has_backup, "the economy is not published, so keep it")
        self.assertIn("Saved locally", captured.output[0])
        self.assertIn("backup stays for the next start", "\n".join(captured.output))

    async def test_a_crash_leaves_the_backup_and_the_next_start_restores_it(self):
        await self.repo.startup()
        await self.db.adjust(10, cash=999)
        await self.repo.autosave()
        await self.db.close()
        crashed = sqlite3.connect(self.db_path)
        crashed.execute("UPDATE users SET cash = 1 WHERE user_id = 10")
        crashed.commit()
        crashed.close()

        with self.assertLogs("economy.backup", level="WARNING") as captured:
            await self.repo.startup()

        self.assertIn("restored the backup", captured.output[0])
        self.assertIsNotNone(self.repo.recovered_at)
        self.assertEqual(_cash(self.db_path), config.STARTING_CASH + 999)
        await self.db.connect()

    async def test_the_warning_says_when_the_backup_was_saved(self):
        await self.repo.startup()
        await self.db.close()

        with self.assertLogs("economy.backup", level="WARNING") as captured:
            await self.repo.startup()

        self.assertIn(self.repo.recovered_at, captured.output[0])
        self.assertRegex(self.repo.recovered_at, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
        await self.db.connect()

    async def test_startup_without_a_database_creates_no_backup(self):
        missing = self.root / "missing.db"
        repo = backups.BackupRepo(str(missing), str(self.root / "fresh"))

        await repo.startup()

        self.assertFalse(repo.has_backup)
        self.assertFalse(missing.exists())

    async def test_autosave_skips_an_unchanged_file(self):
        await self.repo.startup()
        before = len(await commits(self.repo.directory))

        await self.repo.autosave()

        self.assertEqual(len(await commits(self.repo.directory)), before)

    async def test_autosave_commits_a_changed_file(self):
        await self.repo.startup()
        await self.db.adjust(10, cash=77)

        await self.repo.autosave()

        self.assertTrue((await commits(self.repo.directory))[0].startswith("autosave"))
        self.assertEqual(_cash(self.repo.snapshot_path), config.STARTING_CASH + 77)

    async def test_git_missing_only_warns(self):
        with (
            mock.patch.object(backups.subprocess, "run", side_effect=FileNotFoundError("git")),
            self.assertLogs("economy.backup", level="WARNING") as captured,
        ):
            await self.repo.startup()

        self.assertIn("Could not prepare the economy backup", captured.output[0])

    async def test_the_branch_is_named_after_this_device(self):
        await self.repo.startup()

        self.assertTrue(self.repo.branch.startswith("backup/"))
        self.assertEqual(
            await git(self.repo.directory, "symbolic-ref", "--short", "HEAD"), self.repo.branch
        )

    async def test_installing_a_snapshot_throws_away_a_stale_wal(self):
        await self.repo.startup()
        await self.db.close()
        Path(f"{self.db_path}-wal").write_bytes(b"stale")

        self.repo._install(self.repo.snapshot_path)

        self.assertFalse(Path(f"{self.db_path}-wal").exists())
        self.assertEqual(_cash(self.db_path), config.STARTING_CASH)
        await self.db.connect()


class SharingTests(unittest.IsolatedAsyncioTestCase):
    """Several devices, one bare remote, one economy."""

    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.remote = self.root / "remote.git"
        await run("git", "init", "-q", "--bare", str(self.remote))
        self.devices: list[Database] = []

    async def asyncTearDown(self):
        for db in self.devices:
            await db.close()
        self._tmp.cleanup()

    async def device(self, name: str) -> tuple[Database, backups.BackupRepo]:
        db = Database(str(self.root / f"{name}.db"))
        await db.connect()
        await db.adjust(10, cash=0)
        self.devices.append(db)
        repo = backups.BackupRepo(
            str(db.path),
            str(self.root / f"{name}-backups"),
            remote=str(self.remote),
            branch=f"backup/{name}",
        )
        return db, repo

    async def start(self, db: Database, repo: backups.BackupRepo) -> None:
        """Boot like the bot does: restore or pull while the file is closed."""
        await db.close()
        await repo.startup()
        await db.connect()

    async def stop(self, db: Database, repo: backups.BackupRepo) -> None:
        """Stop like the bot does: close the file, publish it, drop the backup."""
        await db.close()
        await repo.shutdown()

    async def shared_cash(self, user_id: int = 10) -> int:
        blob = await git_bytes(
            self.remote, "show", f"{backups.SHARED_BRANCH}:{backups.SNAPSHOT_NAME}"
        )
        path = self.root / "shared.db"
        path.write_bytes(blob)
        return _cash(path, user_id)

    async def test_a_clean_shutdown_publishes_the_economy(self):
        pc, pc_repo = await self.device("pc")
        await pc.adjust(10, cash=5000)
        await pc_repo.startup()

        with self.assertLogs("economy.backup", level="INFO") as captured:
            await self.stop(pc, pc_repo)

        self.assertFalse(pc_repo.has_backup)
        self.assertIn("published and the local backup was cleared", "\n".join(captured.output))
        self.assertEqual(await self.shared_cash(), config.STARTING_CASH + 5000)

    async def test_a_new_device_loads_the_shared_economy(self):
        pc, pc_repo = await self.device("pc")
        await pc.adjust(10, cash=5000)
        await pc_repo.startup()
        await self.stop(pc, pc_repo)

        phone, phone_repo = await self.device("phone")
        await self.start(phone, phone_repo)

        self.assertEqual((await phone.get_user(10))["cash"], config.STARTING_CASH + 5000)
        self.assertEqual(_cash(Path(phone.path)), config.STARTING_CASH + 5000)

    async def test_the_local_state_is_kept_in_history_before_a_pull(self):
        pc, pc_repo = await self.device("pc")
        await pc.adjust(10, cash=4321)
        await pc_repo.startup()
        await self.stop(pc, pc_repo)

        phone, phone_repo = await self.device("phone")
        await phone.adjust(10, cash=10)
        await self.start(phone, phone_repo)

        subjects = await commits(phone_repo.directory)
        self.assertTrue(subjects[0].startswith("loaded the shared economy"))
        kept = await git_bytes(phone_repo.directory, "show", f"HEAD~1:{backups.SNAPSHOT_NAME}")
        kept_path = self.root / "kept.db"
        kept_path.write_bytes(kept)
        self.assertEqual(_cash(kept_path), config.STARTING_CASH + 10)

    async def test_a_leftover_backup_wins_over_the_shared_economy(self):
        phone, phone_repo = await self.device("phone")
        await phone.adjust(10, cash=9000)
        await phone_repo.startup()
        await phone_repo.autosave()
        await phone.close()
        self.devices.remove(phone)

        pc, pc_repo = await self.device("pc")
        await pc.adjust(10, cash=100)
        await pc_repo.startup()
        await self.stop(pc, pc_repo)

        with self.assertLogs("economy.backup", level="WARNING"):
            await phone_repo.startup()

        self.assertEqual(_cash(Path(phone.path)), config.STARTING_CASH + 9000)
        self.assertNotEqual(await self.shared_cash(), config.STARTING_CASH + 9000)

    async def test_starting_never_overwrites_the_shared_economy(self):
        pc, pc_repo = await self.device("pc")
        await pc.adjust(10, cash=5000)
        await pc_repo.startup()
        await self.stop(pc, pc_repo)

        phone, phone_repo = await self.device("phone")
        await self.start(phone, phone_repo)

        self.assertEqual(await self.shared_cash(), config.STARTING_CASH + 5000)

    async def test_autosave_publishes_while_the_bot_runs(self):
        pc, pc_repo = await self.device("pc")
        await pc_repo.startup()
        await pc.adjust(10, cash=77)

        await pc_repo.autosave()

        self.assertTrue(pc_repo.has_backup)
        self.assertEqual(await self.shared_cash(), config.STARTING_CASH + 77)


class BranchNameTests(unittest.TestCase):
    def test_hostile_hostnames_become_valid_branch_names(self):
        with mock.patch.object(backups.socket, "gethostname", return_value="my laptop!"):
            self.assertEqual(backups._host(), "my-laptop-")

    def test_an_empty_hostname_falls_back(self):
        with mock.patch.object(backups.socket, "gethostname", return_value="   "):
            self.assertEqual(backups._host(), "device")


class GitEnvironmentTests(unittest.TestCase):
    def test_git_never_waits_for_a_password(self):
        repo = backups.BackupRepo("x.db", "dir", remote="https://example.com/r.git")

        self.assertEqual(repo._git_env()["GIT_TERMINAL_PROMPT"], "0")

    def test_ssh_remotes_fail_instead_of_prompting(self):
        repo = backups.BackupRepo("x.db", "dir", remote="git@example.com:r.git")

        with mock.patch.dict(backups.os.environ, {}, clear=True):
            self.assertIn("BatchMode=yes", repo._git_env()["GIT_SSH_COMMAND"])

    def test_a_custom_ssh_command_is_left_alone(self):
        repo = backups.BackupRepo("x.db", "dir", remote="git@example.com:r.git")

        with mock.patch.dict(backups.os.environ, {"GIT_SSH_COMMAND": "ssh -p 2222"}):
            self.assertEqual(repo._git_env()["GIT_SSH_COMMAND"], "ssh -p 2222")
