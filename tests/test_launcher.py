"""Tests for the single-file launcher (env, validation, refresh, restart, relaunch)."""

import asyncio
import importlib
import os
import queue
import sys
import tempfile
import types
import unittest
from pathlib import Path
from typing import ClassVar

import start_bot


class EnvTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._original = start_bot.ENV_FILE
        start_bot.ENV_FILE = Path(self._tmp.name) / ".env"

    def tearDown(self):
        start_bot.ENV_FILE = self._original
        self._tmp.cleanup()

    def test_missing_file_reads_empty(self):
        self.assertEqual(start_bot.read_env(), {})

    def test_write_then_read_round_trip(self):
        start_bot.write_env({"DISCORD_TOKEN": "abc.def.ghi", "DISCORD_TEST_GUILD_ID": "123"})
        self.assertEqual(
            start_bot.read_env(),
            {"DISCORD_TOKEN": "abc.def.ghi", "DISCORD_TEST_GUILD_ID": "123"},
        )

    def test_write_preserves_comments_and_other_keys(self):
        start_bot.ENV_FILE.write_text(
            "# my notes\nDISCORD_TOKEN=old.token.here\nDB_PATH=keep.db\nOTHER_KEY=keepme\n",
            encoding="utf-8",
        )
        start_bot.write_env({"DISCORD_TOKEN": "new.token.here", "DB_PATH": "other.db"})

        text = start_bot.ENV_FILE.read_text(encoding="utf-8")
        self.assertIn("# my notes", text)
        self.assertIn("OTHER_KEY=keepme", text)
        self.assertIn("DISCORD_TOKEN=new.token.here", text)
        self.assertIn("DB_PATH=other.db", text)
        self.assertNotIn("old.token.here", text)

    def test_write_updates_in_place_once(self):
        start_bot.write_env({"DISCORD_TOKEN": "one.two.three"})
        start_bot.write_env({"DISCORD_TOKEN": "four.five.six"})
        text = start_bot.ENV_FILE.read_text(encoding="utf-8")
        self.assertEqual(text.count("DISCORD_TOKEN="), 1)
        self.assertIn("four.five.six", text)

    def test_appends_new_keys(self):
        start_bot.ENV_FILE.write_text("DISCORD_TOKEN=a.b.c\n", encoding="utf-8")
        start_bot.write_env({"DISCORD_TOKEN": "a.b.c", "DB_PATH": "x.db"})
        self.assertEqual(start_bot.read_env()["DB_PATH"], "x.db")


class ValidationTests(unittest.TestCase):
    def test_token_validation(self):
        self.assertTrue(start_bot.token_is_valid("MTIzNDU2Nzg5.MTMzNDU.abcdefghijkl"))
        self.assertFalse(start_bot.token_is_valid(""))
        self.assertFalse(start_bot.token_is_valid("   "))
        self.assertFalse(start_bot.token_is_valid("your-bot-token-here"))
        self.assertFalse(start_bot.token_is_valid("no-dots-at-all"))
        self.assertFalse(start_bot.token_is_valid("has spaces.here"))

    def test_dependencies_are_installed(self):
        self.assertEqual(start_bot.missing_dependencies(), [])


class StubVar:
    def __init__(self, value: str = "") -> None:
        self.value = value

    def get(self) -> str:
        return self.value

    def set(self, value: str) -> None:
        self.value = value


class StubButton:
    """tk widgets, reduced to the state the handlers poke at."""

    def __init__(self, state: str = "normal") -> None:
        self.state = state

    def configure(self, **kwargs) -> None:
        if "state" in kwargs:
            self.state = kwargs["state"]

    def __getitem__(self, key: str) -> str:
        if key != "state":
            raise KeyError(key)
        return self.state

    def focus_set(self) -> None:
        pass


class StubRoot:
    def __init__(self) -> None:
        self.scheduled: list = []
        self.destroyed = False

    def after(self, ms, callback) -> None:
        self.scheduled.append((ms, callback))

    def destroy(self) -> None:
        self.destroyed = True


class StubRunner:
    def __init__(self, alive: bool = True) -> None:
        self.alive = alive
        self.stop_requested = False

    def is_alive(self) -> bool:
        return self.alive

    def request_stop(self) -> None:
        self.stop_requested = True


class FakeBotThread:
    """Stands in for BotThread so a start never opens a real bot."""

    instances: ClassVar[list["FakeBotThread"]] = []

    def __init__(self, sink, token: str) -> None:
        self.sink = sink
        self.token = token
        self.started = False
        self.alive = False
        self.stop_requested = False
        FakeBotThread.instances.append(self)

    def start(self) -> None:
        self.started = True
        self.alive = True

    def is_alive(self) -> bool:
        return self.alive

    def request_stop(self) -> None:
        self.stop_requested = True


class StubLauncher:
    """Just enough of Launcher to drive its handlers without opening a window."""

    reload_settings = start_bot.Launcher.reload_settings
    on_refresh = start_bot.Launcher.on_refresh
    relaunch = start_bot.Launcher.relaunch
    on_start = start_bot.Launcher.on_start
    on_stop = start_bot.Launcher.on_stop
    on_restart = start_bot.Launcher.on_restart
    set_running = start_bot.Launcher.set_running
    poll = start_bot.Launcher.poll
    _poll_once = start_bot.Launcher._poll_once
    browse_database = start_bot.Launcher.browse_database

    def __init__(self, token: str = "", running: bool = False) -> None:
        self.token_var = StubVar(token)
        self.guild_var = StubVar("")
        self.db_var = StubVar("economy.db")
        self.token_entry = StubButton()
        self.guild_entry = StubButton()
        self.db_entry = StubButton()
        self.db_button = StubButton()
        self.start_button = StubButton()
        self.stop_button = StubButton("disabled" if running else "normal")
        self.restart_button = StubButton()
        self.refresh_button = StubButton()
        self.log_queue: queue.Queue[str] = queue.Queue()
        self.root = StubRoot()
        self.runner: StubRunner | None = StubRunner() if running else None
        self.restart_pending = False
        self.relaunch_pending = False
        self.relaunch_auto_start = False
        self.status_calls = 0
        self.lines: list[str] = []

    def refresh_status(self) -> None:
        self.status_calls += 1

    def append_log(self, line: str) -> None:
        self.lines.append(line)

    @property
    def transcript(self) -> str:
        return "\n".join(self.lines)


class EnvIsolatedTestCase(unittest.TestCase):
    """Every test gets its own .env, and the real config module comes back intact."""

    KEYS = ("DISCORD_TOKEN", "DISCORD_TEST_GUILD_ID", "DB_PATH", "OTHER_KEY")

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._original_file = start_bot.ENV_FILE
        start_bot.ENV_FILE = Path(self._tmp.name) / ".env"
        self._env_backup = {key: os.environ.get(key) for key in self.KEYS}
        self._module_backup = sys.modules.get("config")

    def tearDown(self):
        for key, value in self._env_backup.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        start_bot.ENV_FILE = self._original_file
        if self._module_backup is not None:
            sys.modules["config"] = self._module_backup
            importlib.reload(self._module_backup)
        else:
            sys.modules.pop("config", None)
        self._tmp.cleanup()

    def write_env(self, text: str) -> None:
        start_bot.ENV_FILE.write_text(text, encoding="utf-8")

    def spawn_relaunch(self) -> list[list[str]]:
        """Capture relaunches so a test can never open a real window."""
        spawned: list[list[str]] = []
        original = start_bot.subprocess.Popen
        start_bot.subprocess.Popen = lambda command, cwd=None: spawned.append(command)
        self.addCleanup(setattr, start_bot.subprocess, "Popen", original)
        return spawned

    def fake_bot_thread(self) -> type[FakeBotThread]:
        original = start_bot.BotThread
        start_bot.BotThread = FakeBotThread
        self.addCleanup(setattr, start_bot, "BotThread", original)
        FakeBotThread.instances.clear()
        return FakeBotThread


class RefreshTests(EnvIsolatedTestCase):
    def test_refresh_reloads_config_from_the_current_env_file(self):
        self.write_env("DISCORD_TOKEN=new.token.here\nDB_PATH=refreshed.db\n")
        os.environ["DISCORD_TOKEN"] = "old.token.here"
        os.environ["DB_PATH"] = "stale.db"

        start_bot.apply_env_to_config()

        self.assertEqual(sys.modules["config"].DISCORD_TOKEN, "new.token.here")
        self.assertEqual(sys.modules["config"].DB_PATH, "refreshed.db")
        self.assertEqual(os.environ["DISCORD_TOKEN"], "new.token.here")
        self.assertEqual(os.environ["DB_PATH"], "refreshed.db")

    def test_refresh_keeps_untouched_keys_and_other_lines(self):
        self.write_env("# note\nDB_PATH=refreshed.db\nOTHER_KEY=keepme\n")
        os.environ["DB_PATH"] = "stale.db"
        os.environ["OTHER_KEY"] = "keepme"

        start_bot.apply_env_to_config()

        self.assertEqual(os.environ["DB_PATH"], "refreshed.db")
        self.assertEqual(os.environ["OTHER_KEY"], "keepme")

    def test_refresh_is_safe_before_the_bot_has_imported_config(self):
        sys.modules.pop("config", None)
        self.write_env("DB_PATH=ignored.db\n")
        os.environ["DB_PATH"] = "keep.db"

        start_bot.apply_env_to_config()

        self.assertEqual(os.environ["DB_PATH"], "keep.db")

    def test_refresh_refills_the_form_and_relaunches(self):
        self.write_env(
            "DISCORD_TOKEN=abc.def.ghi\nDISCORD_TEST_GUILD_ID=1530353609009795203\n"
            "DB_PATH=economy1.db\n"
        )
        stub = StubLauncher(token="typed-but-not-saved")
        spawned = self.spawn_relaunch()

        start_bot.Launcher.on_refresh(stub)

        self.assertEqual(stub.token_var.get(), "abc.def.ghi")
        self.assertEqual(stub.guild_var.get(), "1530353609009795203")
        self.assertEqual(stub.db_var.get(), "economy1.db")
        self.assertEqual(stub.status_calls, 1)
        self.assertIn("Refreshed settings from .env", stub.transcript)
        self.assertEqual(spawned, [start_bot.relaunch_command(False)])
        self.assertTrue(stub.root.destroyed)

    def test_refresh_warns_about_missing_packages(self):
        self.write_env("DISCORD_TOKEN=abc.def.ghi\n")
        stub = StubLauncher()
        spawned = self.spawn_relaunch()
        original = start_bot.missing_dependencies

        def fake_missing() -> list[str]:
            return ["aiosqlite"]

        start_bot.missing_dependencies = fake_missing
        try:
            start_bot.Launcher.on_refresh(stub)
        finally:
            start_bot.missing_dependencies = original

        self.assertIn("missing packages: aiosqlite", stub.transcript)
        self.assertIn("Start installs them", stub.transcript)
        self.assertEqual(spawned, [start_bot.relaunch_command(False)])

    def test_refresh_keeps_the_window_when_the_relaunch_fails(self):
        self.write_env("DISCORD_TOKEN=abc.def.ghi\n")
        stub = StubLauncher(token="abc.def.ghi")
        original = start_bot.subprocess.Popen

        def boom(*args, **kwargs):
            raise OSError("spawn refused")

        start_bot.subprocess.Popen = boom
        self.addCleanup(setattr, start_bot.subprocess, "Popen", original)

        start_bot.Launcher.on_refresh(stub)

        self.assertFalse(stub.root.destroyed)
        self.assertIn("Couldn't relaunch", stub.transcript)
        self.assertIn("Refreshed in place instead", stub.transcript)
        self.assertEqual(stub.refresh_button.state, "normal")
        self.assertEqual(stub.start_button.state, "normal")
        self.assertFalse(stub.relaunch_pending)


class DatabasePathTests(EnvIsolatedTestCase):
    def browse(self, stub, answer: str) -> dict:
        """Open the file dialog as a fake and hand back the arguments it was given."""
        shown: dict = {}

        def dialog(**kwargs):
            shown.update(kwargs)
            return answer

        original = start_bot.filedialog.asksaveasfilename
        start_bot.filedialog.asksaveasfilename = dialog
        self.addCleanup(setattr, start_bot.filedialog, "asksaveasfilename", original)
        start_bot.Launcher.browse_database(stub)
        return shown

    def test_browse_opens_on_the_database_file_being_used_now(self):
        stub = StubLauncher()
        stub.db_var.set(os.path.join(os.getcwd(), "economy1.db"))
        chosen = os.path.join(os.getcwd(), "data", "economy.db")

        shown = self.browse(stub, chosen)

        self.assertEqual(shown["initialdir"], os.getcwd())
        self.assertEqual(shown["initialfile"], "economy1.db")
        self.assertEqual(shown["defaultextension"], ".db")
        self.assertEqual(stub.db_var.get(), chosen)
        self.assertIn("Database file set to", stub.transcript)
        self.assertIn("applies on the next Start or Restart", stub.transcript)

    def test_browse_starts_from_the_default_name_when_the_field_is_empty(self):
        stub = StubLauncher()
        stub.db_var.set("")

        shown = self.browse(stub, "")

        self.assertEqual(shown["initialfile"], "economy.db")
        self.assertEqual(stub.db_var.get(), "")
        self.assertEqual(stub.transcript, "")

    def test_cancelling_the_dialog_keeps_the_current_database(self):
        stub = StubLauncher()
        stub.db_var.set("economy1.db")

        self.browse(stub, "")

        self.assertEqual(stub.db_var.get(), "economy1.db")
        self.assertEqual(stub.transcript, "")

    def test_start_refuses_a_database_folder_that_does_not_exist(self):
        stub = StubLauncher(token="MTIzNDU2Nzg5.MTMzNDU.abcdefghijkl")
        stub.db_var.set(os.path.join("missing-folder-xyz", "economy.db"))
        shown: list = []
        original = start_bot.messagebox.showerror
        start_bot.messagebox.showerror = lambda title, text: shown.append((title, text))
        self.addCleanup(setattr, start_bot.messagebox, "showerror", original)

        start_bot.Launcher.on_start(stub)

        self.assertEqual(len(shown), 1)
        self.assertIn("database folder", shown[0][0].lower())
        self.assertIn("doesn't exist", shown[0][1])
        self.assertIsNone(stub.runner)
        self.assertEqual(start_bot.read_env(), {})


class RelaunchTests(EnvIsolatedTestCase):
    def test_relaunch_command_carries_the_auto_start_flag(self):
        self.assertEqual(
            start_bot.relaunch_command(False),
            [sys.executable, str(start_bot.HERE / "start_bot.py")],
        )
        self.assertEqual(
            start_bot.relaunch_command(True),
            [sys.executable, str(start_bot.HERE / "start_bot.py"), "--auto-start"],
        )

    def test_wants_auto_start_reads_the_flag(self):
        self.assertTrue(start_bot.wants_auto_start(["start_bot.py", "--auto-start"]))
        self.assertFalse(start_bot.wants_auto_start(["start_bot.py"]))
        self.assertFalse(start_bot.wants_auto_start([]))

    def test_refresh_stops_a_running_bot_before_the_relaunch(self):
        self.write_env("DISCORD_TOKEN=abc.def.ghi\n")
        stub = StubLauncher(token="abc.def.ghi", running=True)
        stub.set_running(True)
        spawned = self.spawn_relaunch()
        runner = stub.runner

        start_bot.Launcher.on_refresh(stub)

        self.assertTrue(runner.stop_requested)
        self.assertTrue(stub.relaunch_pending)
        self.assertTrue(stub.relaunch_auto_start)
        self.assertEqual(stub.refresh_button.state, "disabled")
        self.assertEqual(spawned, [])
        self.assertFalse(stub.root.destroyed)
        self.assertIn("Stopping the bot for a relaunch", stub.transcript)

        runner.alive = False
        start_bot.Launcher.poll(stub)

        self.assertFalse(stub.relaunch_pending)
        self.assertEqual(spawned, [start_bot.relaunch_command(True)])
        self.assertTrue(stub.root.destroyed)
        self.assertEqual(stub.root.scheduled, [])
        self.assertIn("Bot stopped - relaunching the launcher", stub.transcript)


class RestartTests(EnvIsolatedTestCase):
    def test_restart_stops_the_bot_and_brings_it_back(self):
        self.write_env("DISCORD_TOKEN=abc.def.ghi\n")
        stub = StubLauncher(token="abc.def.ghi", running=True)
        stub.set_running(True)
        threads = self.fake_bot_thread()
        runner = stub.runner

        start_bot.Launcher.on_restart(stub)

        self.assertTrue(runner.stop_requested)
        self.assertTrue(stub.restart_pending)
        self.assertEqual(stub.restart_button.state, "disabled")
        self.assertIn("Stopping the bot for a restart", stub.transcript)

        runner.alive = False
        start_bot.Launcher.poll(stub)

        self.assertFalse(stub.restart_pending)
        self.assertEqual(len(threads.instances), 1)
        self.assertTrue(threads.instances[0].started)
        self.assertEqual(threads.instances[0].token, "abc.def.ghi")
        self.assertIn("starting it again", stub.transcript)
        self.assertEqual(stub.restart_button.state, "disabled")

    def test_restart_starts_a_bot_that_is_not_running(self):
        self.write_env("DISCORD_TOKEN=abc.def.ghi\n")
        stub = StubLauncher(token="abc.def.ghi")
        threads = self.fake_bot_thread()

        start_bot.Launcher.on_restart(stub)

        self.assertFalse(stub.restart_pending)
        self.assertEqual(len(threads.instances), 1)
        self.assertTrue(threads.instances[0].started)
        self.assertIn("Settings reloaded from .env", stub.transcript)
        self.assertIn("Starting...", stub.transcript)

    def test_poll_reports_ready_when_the_bot_stops_on_its_own(self):
        stub = StubLauncher(running=True)
        stub.set_running(True)

        stub.runner.alive = False
        start_bot.Launcher.poll(stub)

        self.assertEqual(stub.start_button.state, "normal")
        self.assertEqual(stub.stop_button.state, "disabled")
        self.assertIn("Ready.", stub.transcript)
        self.assertEqual(len(stub.root.scheduled), 1)

    def test_a_failing_tick_does_not_freeze_the_log(self):
        stub = StubLauncher()

        def boom() -> bool:
            raise RuntimeError("widget exploded")

        stub._poll_once = boom

        start_bot.Launcher.poll(stub)

        self.assertIn("log pump failed - widget exploded", stub.transcript)
        self.assertEqual(len(stub.root.scheduled), 1)

    def test_set_running_locks_the_restart_button_while_the_bot_runs(self):
        stub = StubLauncher()

        stub.set_running(True)

        self.assertEqual(stub.restart_button.state, "disabled")
        self.assertEqual(stub.start_button.state, "disabled")
        self.assertEqual(stub.stop_button.state, "normal")

        stub.set_running(False)

        self.assertEqual(stub.restart_button.state, "normal")
        self.assertEqual(stub.stop_button.state, "disabled")


class FreshBotStartTests(EnvIsolatedTestCase):
    def test_drop_project_modules_forgets_code_but_keeps_libraries(self):
        names = (
            "backups",
            "bot",
            "config",
            "database",
            "mechanics",
            "utils",
            "cogs",
            "cogs.economy",
            "cogs.owner",
        )
        stash = {name: sys.modules.get(name) for name in names}
        for name in names:
            sys.modules[name] = types.ModuleType(name)

        def restore():
            for name, module in stash.items():
                if module is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = module

        self.addCleanup(restore)
        sys_module = sys.modules["sys"]

        start_bot.drop_project_modules()

        for name in names:
            self.assertNotIn(name, sys.modules)
        self.assertIs(sys.modules["sys"], sys_module)

    def test_starting_the_bot_reloads_the_env_and_imports_fresh_code(self):
        events = []
        original_bot = sys.modules.get("bot")
        original_load = start_bot.load_env_file
        original_drop = start_bot.drop_project_modules

        def restore():
            if original_bot is None:
                sys.modules.pop("bot", None)
            else:
                sys.modules["bot"] = original_bot

        self.addCleanup(restore)
        self.addCleanup(setattr, start_bot, "load_env_file", original_load)
        self.addCleanup(setattr, start_bot, "drop_project_modules", original_drop)

        fake_bot = types.ModuleType("bot")

        class FakeEconomyBot:
            async def __aenter__(self):
                events.append("enter")
                return self

            async def __aexit__(self, *exc):
                return False

            async def start(self, token):
                events.append(("start", token))

        fake_bot.EconomyBot = FakeEconomyBot
        start_bot.load_env_file = lambda: events.append("env")

        def fake_drop():
            events.append("drop")
            sys.modules["bot"] = fake_bot

        start_bot.drop_project_modules = fake_drop
        sys.modules.pop("bot", None)

        runner = start_bot.BotThread(queue.Queue(), "abc.def.ghi")
        asyncio.run(runner._main())

        self.assertEqual(events, ["env", "drop", "enter", ("start", "abc.def.ghi")])


if __name__ == "__main__":
    unittest.main()
