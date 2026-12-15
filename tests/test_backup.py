"""Tests for the git-backed database: backups, sharing, and crash recovery."""

import asyncio
import os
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


class BackupRepoTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "live.db"
        self.db = Database(str(self.db_path))
        await self.db.connect()
        self.repo = backups.BackupRepo(str(self.db_path), str(self.root / "backups"))

    async def asyncTearDown(self):
        await self.db.close()
        self._tmp.cleanup()

    async def test_startup_commits_the_database_file(self):
        await self.repo.startup()

        self.assertTrue((await commits(self.repo.directory))[0].startswith("startup"))
        self.assertTrue((self.repo.directory / backups.SNAPSHOT_NAME).exists())

    async def test_shutdown_commits_the_new_balance(self):
        await self.repo.startup()
        await self.db.adjust(10, cash=250)
        await self.repo.shutdown()

        subjects = await commits(self.repo.directory)
        self.assertEqual(len(subjects), 2)
        self.assertTrue(subjects[0].startswith("shutdown"))
        self.assertTrue(subjects[1].startswith("startup"))
        self.assertEqual(_cash(self.repo.snapshot_path, 10), config.STARTING_CASH + 250)

    async def test_wal_rows_that_are_not_checkpointed_still_reach_the_snapshot(self):
        await self.db.adjust(10, cash=99)

        await self.repo.startup()

        self.assertEqual(_cash(self.repo.snapshot_path, 10), config.STARTING_CASH + 99)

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
        self.assertEqual(_cash(self.repo.snapshot_path, 10), config.STARTING_CASH + 77)

    async def test_a_failed_push_is_logged_but_keeps_the_commit(self):
        repo = backups.BackupRepo(
            str(self.db_path),
            str(self.root / "offline"),
            remote=str(self.root / "does-not-exist"),
        )

        with self.assertLogs("economy.backup", level="WARNING") as captured:
            await repo.startup()

        self.assertIn("Saved locally", captured.output[0])
        self.assertEqual(len(await commits(repo.directory)), 1)

    async def test_git_missing_only_warns(self):
        with (
            mock.patch.object(backups.subprocess, "run", side_effect=FileNotFoundError("git")),
            self.assertLogs("economy.backup", level="WARNING") as captured,
        ):
            await self.repo.startup()

        self.assertIn("Could not load the shared economy", captured.output[0])

    async def test_the_branch_is_named_after_this_device(self):
        await self.repo.startup()

        self.assertTrue(self.repo.branch.startswith("backup/"))
        self.assertEqual(
            await git(self.repo.directory, "symbolic-ref", "--short", "HEAD"), self.repo.branch
        )

    async def test_installing_a_snapshot_throws_away_a_stale_wal(self):
        await self.db.adjust(10, cash=42)
        await self.repo.startup()
        await self.db.close()
        live = Path(self.db_path)
        Path(f"{live}-wal").write_bytes(b"stale")

        self.repo._install(self.repo.snapshot_path)

        self.assertFalse(Path(f"{live}-wal").exists())
        self.assertEqual(_cash(live, 10), config.STARTING_CASH + 42)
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
        self.devices.append(db)
        repo = backups.BackupRepo(
            str(db.path),
            str(self.root / f"{name}-backups"),
            remote=str(self.remote),
            branch=f"backup/{name}",
        )
        return db, repo

    def age(self, db: Database, seconds: float) -> None:
        past = os.path.getmtime(db.path) - seconds
        for suffix in ("", "-wal", "-shm"):
            path = Path(f"{db.path}{suffix}")
            if path.exists():
                os.utime(path, (past, past))

    async def start(self, db: Database, repo: backups.BackupRepo, age: float = 0.0) -> None:
        """Boot like the bot does: pull while the file is closed, then connect."""
        await db.close()
        if age:
            self.age(db, age)
        await repo.startup()
        await db.connect()

    async def stop(self, db: Database, repo: backups.BackupRepo) -> None:
        """Stop like the bot does: close the file, then publish it."""
        await db.close()
        await repo.shutdown()

    async def shared_cash(self, user_id: int = 10) -> int:
        reader = backups.BackupRepo(
            str(self.root / "reader.db"),
            str(self.root / "reader-backups"),
            remote=str(self.remote),
            branch="backup/reader",
        )
        with mock.patch.object(reader, "_push"):
            await reader.startup()
        return _cash(reader.snapshot_path, user_id)

    async def test_second_device_loads_the_first_devices_economy(self):
        pc, pc_repo = await self.device("pc")
        await pc.adjust(10, cash=5000)
        await self.stop(pc, pc_repo)

        phone, phone_repo = await self.device("phone")
        await self.start(phone, phone_repo, age=3600)

        self.assertEqual((await phone.get_user(10))["cash"], config.STARTING_CASH + 5000)
        self.assertEqual(_cash(Path(phone.path), 10), config.STARTING_CASH + 5000)

    async def test_a_device_that_crashed_keeps_its_own_newer_economy(self):
        pc, pc_repo = await self.device("pc")
        await pc.adjust(10, cash=100)
        await self.stop(pc, pc_repo)

        phone, phone_repo = await self.device("phone")
        await phone.adjust(10, cash=9000)
        await self.start(phone, phone_repo, age=-3600)

        self.assertEqual(_cash(Path(phone.path), 10), config.STARTING_CASH + 9000)
        self.assertEqual(await self.shared_cash(), config.STARTING_CASH + 9000)

    async def test_the_pulled_copy_replaces_the_shared_economy(self):
        pc, pc_repo = await self.device("pc")
        await pc.adjust(10, cash=1234)
        await self.stop(pc, pc_repo)

        phone, phone_repo = await self.device("phone")
        await phone.adjust(10, cash=1)
        await self.start(phone, phone_repo, age=3600)
        await self.stop(phone, phone_repo)

        self.assertEqual(_cash(Path(phone.path), 10), config.STARTING_CASH + 1234)
        self.assertEqual(await self.shared_cash(), config.STARTING_CASH + 1234)

    async def test_the_local_state_stays_in_the_repo_before_a_pull(self):
        pc, pc_repo = await self.device("pc")
        await pc.adjust(10, cash=4321)
        await self.stop(pc, pc_repo)

        phone, phone_repo = await self.device("phone")
        await phone.adjust(10, cash=10)
        await self.start(phone, phone_repo, age=3600)

        subjects = await commits(phone_repo.directory)
        self.assertTrue(any(subject.startswith("startup") for subject in subjects))
        self.assertTrue(subjects[0].startswith("pulled the shared economy"))
        kept = await git_bytes(phone_repo.directory, "show", "HEAD~1:economy.db")
        kept_path = self.root / "kept.db"
        kept_path.write_bytes(kept)
        self.assertEqual(_cash(kept_path, 10), config.STARTING_CASH + 10)

    async def test_the_pre_pull_state_is_published_before_the_pull(self):
        pc, pc_repo = await self.device("pc")
        await pc.adjust(10, cash=4321)
        await self.stop(pc, pc_repo)

        phone, phone_repo = await self.device("phone")
        await phone.adjust(10, cash=10)
        await self.start(phone, phone_repo, age=3600)

        kept = await git_bytes(self.remote, "show", "backup/phone~1:economy.db")
        kept_path = self.root / "remote-kept.db"
        kept_path.write_bytes(kept)
        self.assertEqual(_cash(kept_path, 10), config.STARTING_CASH + 10)

    async def test_restarting_the_same_device_does_not_pull_its_own_work_back(self):
        pc, pc_repo = await self.device("pc")
        await pc.adjust(10, cash=55)
        await self.stop(pc, pc_repo)
        self.devices.remove(pc)

        again = backups.BackupRepo(
            str(pc.path),
            str(self.root / "pc-backups"),
            remote=str(self.remote),
            branch="backup/pc",
        )
        await again.startup()

        subjects = await commits(again.directory)
        self.assertFalse([line for line in subjects if line.startswith("pulled")])
        self.assertEqual(_cash(Path(pc.path), 10), config.STARTING_CASH + 55)

    async def test_a_second_device_never_pushes_its_old_data_over_a_pull(self):
        pc, pc_repo = await self.device("pc")
        await pc.adjust(10, cash=5000)
        await self.stop(pc, pc_repo)

        phone, phone_repo = await self.device("phone")
        await self.start(phone, phone_repo, age=3600)
        await self.stop(phone, phone_repo)

        self.assertEqual(await self.shared_cash(), config.STARTING_CASH + 5000)


def _cash(path: Path, user_id: int) -> int:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT cash FROM users WHERE user_id = ?", (user_id,)).fetchone()[0]
    finally:
        conn.close()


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

        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIn("BatchMode=yes", repo._git_env()["GIT_SSH_COMMAND"])

    def test_a_custom_ssh_command_is_left_alone(self):
        repo = backups.BackupRepo("x.db", "dir", remote="git@example.com:r.git")

        with mock.patch.dict(os.environ, {"GIT_SSH_COMMAND": "ssh -p 2222"}):
            self.assertEqual(repo._git_env()["GIT_SSH_COMMAND"], "ssh -p 2222")
