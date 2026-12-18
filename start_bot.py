"""One-file launcher for the economy bot.

First run:  fill in your bot token (and optionally a test server ID), press
"Start Program And Bot".
Later runs: the settings are read back from .env, so you only press
"Start Program And Bot".
Edited .env or start_bot.py by hand? Press "Refresh" - it reloads the settings,
closes this window and opens a fresh one built from the newest code. A bot that
was running is stopped first and started again in the new launcher.
Changed code or settings? Press "Restart Bot" - it reloads the settings and
code, then stops + starts the bot in one go.

Run it with:  python start_bot.py
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
import traceback
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext

HERE = Path(__file__).resolve().parent
os.chdir(HERE)
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

ENV_FILE = HERE / ".env"
LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"

REQUIRED_MODULES = (
    ("discord", "discord.py"),
    ("aiosqlite", "aiosqlite"),
    ("dotenv", "python-dotenv"),
)

GREEN = "#1f9d55"
AMBER = "#b45309"
RED = "#b91c1c"
BLUE = "#1d4ed8"
GREY = "#6b7280"


# --------------------------------------------------------------------- .env


def read_env() -> dict[str, str]:
    values: dict[str, str] = {}
    if not ENV_FILE.exists():
        return values
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        values[key.strip()] = value.strip()
    return values


def write_env(values: dict[str, str]) -> None:
    """Update our keys in .env while keeping every other line intact."""
    lines: list[str] = []
    written: set[str] = set()
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                key = stripped.partition("=")[0].strip()
                if key in values:
                    lines.append(f"{key}={values[key]}")
                    written.add(key)
                    continue
            lines.append(line)
    for key, value in values.items():
        if key not in written:
            lines.append(f"{key}={value}")
    ENV_FILE.write_text("\n".join(lines).rstrip("\n") + "\n", encoding="utf-8")


def token_is_valid(token: str) -> bool:
    token = token.strip()
    if not token or token.startswith("your-bot") or " " in token:
        return False
    return "." in token


def missing_dependencies() -> list[str]:
    missing: list[str] = []
    for module, package in REQUIRED_MODULES:
        try:
            importlib.import_module(module)
        except ImportError:
            missing.append(package)
    return missing


PROJECT_MODULES = ("backups", "bot", "config", "database", "mechanics", "utils")


def load_env_file() -> None:
    """Push the current .env into the process environment, overriding stale values."""
    from dotenv import load_dotenv

    load_dotenv(ENV_FILE, override=True)


def drop_project_modules() -> None:
    """Forget project modules so the next import reads the files on disk."""
    for name in list(sys.modules):
        if name in PROJECT_MODULES or name == "cogs" or name.startswith("cogs."):
            sys.modules.pop(name, None)


def apply_env_to_config() -> None:
    """Push the current .env into the process environment and reload config.

    config reads the environment at import time and load_dotenv() never
    overwrites what is already set, so a plain reload would keep the old
    values. Only meaningful once the bot has imported config at least once.
    """
    if "config" not in sys.modules:
        return
    load_env_file()
    importlib.reload(sys.modules["config"])


def relaunch_command(auto_start: bool) -> list[str]:
    """How to spawn a fresh copy of this launcher."""
    command = [sys.executable, str(HERE / "start_bot.py")]
    if auto_start:
        command.append("--auto-start")
    return command


def wants_auto_start(argv: list[str] | None = None) -> bool:
    """True when a Refresh relaunch asked for the bot to come back up."""
    return "--auto-start" in (sys.argv if argv is None else argv)


# --------------------------------------------------------------------- logs


class QueueLogHandler(logging.Handler):
    def __init__(self, sink: queue.Queue[str]) -> None:
        super().__init__()
        self.sink = sink

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.sink.put(self.format(record))
        except Exception:  # noqa: BLE001 - a log handler must never raise
            self.handleError(record)


class BotThread(threading.Thread):
    """Runs the bot (and any dependency install) off the GUI thread."""

    def __init__(self, sink: queue.Queue[str], token: str) -> None:
        super().__init__(daemon=True, name="economy-bot")
        self.sink = sink
        self.token = token
        self.bot = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.stop_requested = False

    def log(self, message: str, level: str = "INFO") -> None:
        stamp = time.strftime("%H:%M:%S")
        self.sink.put(f"{stamp} {level:<7} launcher: {message}")

    # -- thread entry point ------------------------------------------
    def run(self) -> None:
        try:
            missing = missing_dependencies()
            if missing:
                self.log(f"Installing missing packages: {', '.join(missing)}")
                ok, output = _pip_install(missing)
                for line in output.splitlines():
                    if line.strip():
                        self.log(line.strip(), "PIP")
                if not ok or missing_dependencies():
                    raise RuntimeError("Could not install the required packages - see the log above.")
            self._serve()
        except Exception:  # noqa: BLE001 - the thread must report any failure
            for line in traceback.format_exc().splitlines():
                self.log(line, "ERROR")
            self.log("The bot could not start - fix the error above and press Start again.", "ERROR")

    def _serve(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self.loop = loop
        try:
            loop.run_until_complete(self._main())
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            finally:
                loop.close()
                self.loop = None

    async def _main(self) -> None:
        load_env_file()
        drop_project_modules()
        import bot as bot_module

        if self.stop_requested:
            self.log("Start cancelled.")
            return
        self.bot = bot_module.EconomyBot()
        self.log("Connecting to Discord...")
        async with self.bot:
            await self.bot.start(self.token)
        self.log("Bot stopped. Press Start to run it again.")

    # -- control ------------------------------------------------------
    def request_stop(self) -> None:
        self.stop_requested = True
        if self.bot is None or self.loop is None or not self.loop.is_running():
            return
        asyncio.run_coroutine_threadsafe(self._shutdown(), self.loop)

    async def _shutdown(self) -> None:
        self.log("Stopping the bot...")
        try:
            await self.bot.close()
        except Exception:  # noqa: BLE001 - stopping must never raise
            for line in traceback.format_exc().splitlines():
                self.log(line, "ERROR")


def _pip_install(packages: list[str]) -> tuple[bool, str]:
    command = [sys.executable, "-m", "pip", "install", *packages]
    try:
        result = subprocess.run(command, capture_output=True, text=True, cwd=str(HERE), check=False)
    except OSError as exc:
        return False, str(exc)
    return result.returncode == 0, (result.stdout + result.stderr).strip()


# --------------------------------------------------------------------- GUI


class Launcher:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.log_queue: queue.Queue[str] = queue.Queue()
        self.runner: BotThread | None = None
        self.restart_pending = False
        self.relaunch_pending = False
        self.relaunch_auto_start = False

        root.title("Economy Bot - Launcher")
        root.geometry("780x580")
        root.minsize(680, 500)
        root.protocol("WM_DELETE_WINDOW", self.on_close)

        self._configure_logging()

        saved = read_env()
        self.token_var = tk.StringVar(value=saved.get("DISCORD_TOKEN", ""))
        self.guild_var = tk.StringVar(value=saved.get("DISCORD_TEST_GUILD_ID", ""))
        self.db_var = tk.StringVar(value=saved.get("DB_PATH", "") or "economy.db")
        self.show_token_var = tk.BooleanVar(value=False)
        self.token_var.trace_add("write", lambda *_: self.refresh_status())

        self._build_form(saved)
        self._build_log()
        self.refresh_status()
        self.set_running(False)
        self.poll()
        if wants_auto_start():
            self.append_log(
                f"{time.strftime('%H:%M:%S')} INFO   launcher: Refresh relaunched this window - starting the bot again."
            )
            self.on_start()

    # -- logging ------------------------------------------------------
    def _configure_logging(self) -> None:
        formatter = logging.Formatter(LOG_FORMAT)
        queue_handler = QueueLogHandler(self.log_queue)
        queue_handler.setFormatter(formatter)
        console_handler = logging.StreamHandler(sys.stderr)
        console_handler.setFormatter(formatter)
        root_logger = logging.getLogger()
        root_logger.addHandler(queue_handler)
        root_logger.addHandler(console_handler)
        root_logger.setLevel(logging.INFO)

    # -- widgets ------------------------------------------------------
    def _build_form(self, saved: dict[str, str]) -> None:
        form = tk.Frame(self.root, padx=14, pady=12)
        form.pack(fill="x")

        tk.Label(form, text="Economy Bot Launcher", font=("Segoe UI", 14, "bold")).grid(
            row=0, column=0, columnspan=3, sticky="w"
        )

        self.status_label = tk.Label(form, text="", font=("Segoe UI", 9), anchor="w")
        self.status_label.grid(row=1, column=0, columnspan=3, sticky="w", pady=(2, 10))

        tk.Label(form, text="Bot token").grid(row=2, column=0, sticky="w")
        self.token_entry = tk.Entry(form, textvariable=self.token_var, show="*", width=52)
        self.token_entry.grid(row=2, column=1, sticky="ew", padx=(10, 6), pady=3)
        tk.Checkbutton(
            form, text="Show", variable=self.show_token_var, command=self.toggle_token
        ).grid(row=2, column=2, sticky="w")

        tk.Label(form, text="Test server ID").grid(row=3, column=0, sticky="w")
        self.guild_entry = tk.Entry(form, textvariable=self.guild_var, width=52)
        self.guild_entry.grid(row=3, column=1, sticky="ew", padx=(10, 6), pady=3)
        tk.Label(
            form,
            text="Optional: commands appear instantly in this server instead of taking up to an hour.",
            fg=GREY,
            font=("Segoe UI", 8),
        ).grid(row=4, column=1, sticky="w", padx=(10, 6))

        tk.Label(form, text="Database file").grid(row=5, column=0, sticky="w")
        self.db_entry = tk.Entry(form, textvariable=self.db_var, width=52)
        self.db_entry.grid(row=5, column=1, sticky="ew", padx=(10, 6), pady=3)
        self.db_button = tk.Button(
            form, text="Browse…", command=self.browse_database, relief="flat", cursor="hand2"
        )
        self.db_button.grid(row=5, column=2, sticky="w")

        buttons = tk.Frame(form)
        buttons.grid(row=6, column=0, columnspan=3, sticky="w", pady=(14, 0))
        self.start_button = tk.Button(
            buttons,
            text="Start Program And Bot",
            command=self.on_start,
            bg=GREEN,
            fg="white",
            activebackground="#15803d",
            activeforeground="white",
            font=("Segoe UI", 10, "bold"),
            padx=12,
            pady=6,
            relief="flat",
            cursor="hand2",
        )
        self.start_button.pack(side="left")
        self.stop_button = tk.Button(
            buttons,
            text="Stop Bot",
            command=self.on_stop,
            bg=RED,
            fg="white",
            activebackground="#991b1b",
            activeforeground="white",
            font=("Segoe UI", 10),
            padx=12,
            pady=6,
            relief="flat",
            cursor="hand2",
            state="disabled",
        )
        self.stop_button.pack(side="left", padx=(10, 0))

        self.restart_button = tk.Button(
            buttons,
            text="Restart Bot",
            command=self.on_restart,
            bg=BLUE,
            fg="white",
            activebackground="#1e40af",
            activeforeground="white",
            font=("Segoe UI", 10),
            padx=12,
            pady=6,
            relief="flat",
            cursor="hand2",
        )
        self.restart_button.pack(side="left", padx=(10, 0))

        self.refresh_button = tk.Button(
            buttons,
            text="Refresh",
            command=self.on_refresh,
            bg=AMBER,
            fg="white",
            activebackground="#92400e",
            activeforeground="white",
            font=("Segoe UI", 10),
            padx=12,
            pady=6,
            relief="flat",
            cursor="hand2",
        )
        self.refresh_button.pack(side="left", padx=(10, 0))

        tk.Label(
            form,
            text="Token: Discord Developer Portal > your app > Bot > Reset Token / Copy",
            fg=GREY,
            font=("Segoe UI", 8),
        ).grid(row=7, column=0, columnspan=3, sticky="w", pady=(8, 0))

        form.columnconfigure(1, weight=1)

    def _build_log(self) -> None:
        frame = tk.Frame(self.root, padx=14)
        frame.pack(fill="both", expand=True, pady=(0, 12))
        tk.Label(frame, text="Log", font=("Segoe UI", 10, "bold")).pack(anchor="w")
        self.log_text = scrolledtext.ScrolledText(
            frame, height=14, state="disabled", bg="#111827", fg="#d1d5db",
            font=("Consolas", 9), relief="flat", wrap="word",
        )
        self.log_text.pack(fill="both", expand=True, pady=(4, 0))

    def toggle_token(self) -> None:
        self.token_entry.configure(show="" if self.show_token_var.get() else "*")

    def browse_database(self) -> None:
        """Point the bot at a database file anywhere on disk, keeping the current one as default."""
        current = os.path.abspath(self.db_var.get().strip() or "economy.db")
        chosen = filedialog.asksaveasfilename(
            title="Choose the database file",
            initialdir=os.path.dirname(current),
            initialfile=os.path.basename(current),
            defaultextension=".db",
            filetypes=[("SQLite database", "*.db"), ("All files", "*.*")],
        )
        if not chosen:
            return
        self.db_var.set(chosen)
        self.append_log(
            f"{time.strftime('%H:%M:%S')} INFO   launcher: Database file set to {chosen} - "
            "it applies on the next Start or Restart."
        )

    def refresh_status(self) -> None:
        token = self.token_var.get().strip()
        if token_is_valid(token):
            text = "Settings loaded from .env - press Start Program And Bot."
            color = GREEN
        elif token:
            text = "That token doesn't look right - it should contain a '.' and no spaces."
            color = AMBER
        elif ENV_FILE.exists():
            text = "No token saved yet - paste your bot token, then press Start."
            color = AMBER
        else:
            text = "First run - paste your bot token, then press Start Program And Bot."
            color = GREY
        self.status_label.configure(text=text, fg=color)

    def append_log(self, line: str) -> None:
        self.log_text.configure(state="normal")
        self.log_text.insert("end", line.rstrip("\n") + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def set_running(self, running: bool) -> None:
        state = "disabled" if running else "normal"
        self.token_entry.configure(state=state)
        self.guild_entry.configure(state=state)
        self.db_entry.configure(state=state)
        self.db_button.configure(state=state)
        self.start_button.configure(state=state)
        self.restart_button.configure(state=state)
        self.stop_button.configure(state="normal" if running else "disabled")

    # -- actions ------------------------------------------------------
    def reload_settings(self) -> None:
        """Pull .env back into the form and into the config module."""
        saved = read_env()
        self.token_var.set(saved.get("DISCORD_TOKEN", ""))
        self.guild_var.set(saved.get("DISCORD_TEST_GUILD_ID", ""))
        self.db_var.set(saved.get("DB_PATH", "") or "economy.db")
        apply_env_to_config()
        self.refresh_status()

    def on_refresh(self) -> None:
        self.reload_settings()

        missing = missing_dependencies()
        stamp = time.strftime("%H:%M:%S")
        if missing:
            self.append_log(
                f"{stamp} INFO   launcher: Refreshed from .env - missing packages: "
                f"{', '.join(missing)} (Start installs them)."
            )
        else:
            self.append_log(f"{stamp} INFO   launcher: Refreshed settings from .env.")

        self.relaunch_auto_start = self.runner is not None and self.runner.is_alive()
        self.relaunch_pending = True
        self.refresh_button.configure(state="disabled")
        if self.relaunch_auto_start:
            self.append_log(f"{stamp} INFO   launcher: Stopping the bot for a relaunch...")
            self.on_stop()
        else:
            self.relaunch()

    def relaunch(self) -> bool:
        """Close this window and open a fresh one built from the newest code.

        Returns True when this window is gone, so callers stop touching widgets.
        """
        stamp = time.strftime("%H:%M:%S")
        try:
            subprocess.Popen(relaunch_command(self.relaunch_auto_start), cwd=str(HERE))
        except OSError as exc:
            self.append_log(f"{stamp} ERROR  launcher: Couldn't relaunch - {exc}")
            self.relaunch_pending = False
            self.relaunch_auto_start = False
            self.set_running(False)
            self.refresh_button.configure(state="normal")
            self.append_log(f"{stamp} INFO   launcher: Refreshed in place instead.")
            return False
        self.append_log(f"{stamp} INFO   launcher: Relaunching the launcher...")
        self.root.destroy()
        return True

    def on_start(self) -> None:
        if self.runner is not None and self.runner.is_alive():
            return
        token = self.token_var.get().strip()
        if not token_is_valid(token):
            messagebox.showerror(
                "Missing token",
                "Paste your bot token first.\n\n"
                "Discord Developer Portal > your application > Bot > Reset Token / Copy",
            )
            self.token_entry.focus_set()
            return

        guild = self.guild_var.get().strip()
        if guild and not guild.isdigit():
            messagebox.showerror("Bad server ID", "The test server ID must be a number (17-20 digits).")
            return

        db_path = self.db_var.get().strip() or "economy.db"
        db_folder = os.path.dirname(os.path.abspath(db_path))
        if not os.path.isdir(db_folder):
            messagebox.showerror(
                "Bad database folder",
                "That database folder doesn't exist:\n" + db_folder,
            )
            return

        write_env(
            {
                "DISCORD_TOKEN": token,
                "DISCORD_TEST_GUILD_ID": guild,
                "DB_PATH": db_path,
            }
        )
        self.restart_pending = False
        apply_env_to_config()
        self.refresh_status()

        self.append_log("-" * 60)
        self.append_log(f"{time.strftime('%H:%M:%S')} INFO   launcher: Starting...")
        self.runner = BotThread(self.log_queue, token)
        self.runner.start()
        self.set_running(True)

    def on_stop(self) -> None:
        if self.runner is None:
            return
        self.runner.request_stop()
        self.stop_button.configure(state="disabled")

    def on_restart(self) -> None:
        self.reload_settings()
        self.append_log(f"{time.strftime('%H:%M:%S')} INFO   launcher: Settings reloaded from .env.")
        if self.runner is not None and self.runner.is_alive():
            self.restart_pending = True
            self.restart_button.configure(state="disabled")
            self.append_log(
                f"{time.strftime('%H:%M:%S')} INFO   launcher: Stopping the bot for a restart..."
            )
            self.on_stop()
        else:
            self.on_start()

    def poll(self) -> None:
        """Drain the log and watch the bot thread.

        This must never die: one raised tick would stop every later tick and
        freeze the log window with no way to see why.
        """
        try:
            if self._poll_once():
                return
        except Exception as exc:  # noqa: BLE001 - a raised tick must not kill the pump
            try:
                self.append_log(f"{time.strftime('%H:%M:%S')} ERROR  launcher: log pump failed - {exc}")
            except Exception:  # noqa: BLE001 - the window itself may be gone
                return
        self.root.after(150, self.poll)

    def _poll_once(self) -> bool:
        """One tick of the pump; returns True once this window has been closed."""
        while True:
            try:
                line = self.log_queue.get_nowait()
            except queue.Empty:
                break
            self.append_log(line)

        if self.runner is not None and not self.runner.is_alive() and self.start_button["state"] == "disabled":
            if self.relaunch_pending:
                self.relaunch_pending = False
                self.append_log(
                    f"{time.strftime('%H:%M:%S')} INFO   launcher: Bot stopped - relaunching the launcher..."
                )
                return self.relaunch()
            if self.restart_pending:
                self.restart_pending = False
                self.append_log(
                    f"{time.strftime('%H:%M:%S')} INFO   launcher: Bot stopped - starting it again..."
                )
                self.on_start()
            else:
                self.set_running(False)
                self.append_log(f"{time.strftime('%H:%M:%S')} INFO   launcher: Ready.")
        return False

    def on_close(self) -> None:
        if self.runner is not None and self.runner.is_alive():
            if not messagebox.askyesno(
                "Bot is running",
                "The bot is still running. Stop it and quit?",
            ):
                return
            self.runner.request_stop()
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    try:
        root.call("tk", "scaling", 1.0)
    except tk.TclError:
        pass
    Launcher(root)
    root.mainloop()


if __name__ == "__main__":
    main()
