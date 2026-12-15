"""Tests for the git-backed database snapshots."""

import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import backups
import config
from database import Database


def git(directory: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=directory,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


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
        await self.repo.snapshot("startup")

        self.assertEqual(
            git(self.repo.directory, "log", "--format=%s").splitlines()[0][:7], "startup"
        )
        self.assertTrue((self.repo.directory / backups.SNAPSHOT_NAME).exists())
        self.assertEqual(git(self.repo.directory, "status", "--porcelain"), "")

    async def test_shutdown_commits_the_new_balance(self):
        await self.repo.snapshot("startup")
        await self.db.adjust(10, cash=250)
        await self.repo.snapshot("shutdown")

        subjects = git(self.repo.directory, "log", "--format=%s").splitlines()
        self.assertEqual(len(subjects), 2)
        self.assertTrue(subjects[0].startswith("shutdown"))
        self.assertTrue(subjects[1].startswith("startup"))

        stored = sqlite3.connect(self.repo.snapshot_path)
        try:
            cash = stored.execute("SELECT cash FROM users WHERE user_id = 10").fetchone()[0]
        finally:
            stored.close()
        self.assertEqual(cash, config.STARTING_CASH + 250)

    async def test_wal_rows_that_are_not_checkpointed_still_reach_the_snapshot(self):
        await self.db.adjust(10, cash=99)

        await self.repo.snapshot("startup")

        stored = sqlite3.connect(self.repo.snapshot_path)
        try:
            cash = stored.execute("SELECT cash FROM users WHERE user_id = 10").fetchone()[0]
        finally:
            stored.close()
        self.assertEqual(cash, config.STARTING_CASH + 99)

    async def test_a_missing_database_creates_no_repo(self):
        missing = backups.BackupRepo(str(self.root / "nothing.db"), str(self.root / "never"))

        await missing.snapshot("startup")

        self.assertFalse(missing.directory.exists())

    async def test_a_failed_push_is_logged_but_keeps_the_commit(self):
        repo = backups.BackupRepo(
            str(self.db_path),
            str(self.root / "backups"),
            remote=str(self.root / "does-not-exist"),
        )

        with self.assertLogs("economy.backup", level="WARNING") as captured:
            await repo.snapshot("startup")

        self.assertIn("Backup kept locally", captured.output[0])
        self.assertEqual(len(git(repo.directory, "log", "--format=%s").splitlines()), 1)

    async def test_git_missing_only_warns(self):
        with (
            mock.patch.object(backups.subprocess, "run", side_effect=FileNotFoundError("git")),
            self.assertLogs("economy.backup", level="WARNING") as captured,
        ):
            await self.repo.snapshot("startup")

        self.assertIn("Database backup failed", captured.output[0])

    async def test_the_branch_is_named_after_this_device(self):
        await self.repo.snapshot("startup")

        self.assertTrue(self.repo.branch.startswith("backup/"))
        self.assertEqual(git(self.repo.directory, "symbolic-ref", "--short", "HEAD"), self.repo.branch)


class BranchNameTests(unittest.TestCase):
    def test_hostile_hostnames_become_valid_branch_names(self):
        with mock.patch.object(backups.socket, "gethostname", return_value="my laptop!"):
            self.assertEqual(backups._host(), "my-laptop-")

    def test_an_empty_hostname_falls_back(self):
        with mock.patch.object(backups.socket, "gethostname", return_value="   "):
            self.assertEqual(backups._host(), "device")
