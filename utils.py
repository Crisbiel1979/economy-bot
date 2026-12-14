"""Shared helpers: embeds, amount parsing, jail/cooldown guards."""

from __future__ import annotations

import asyncio
import logging
import time

import discord

import config
import mechanics

log = logging.getLogger(__name__)

GREEN = 0x2ECC71
RED = 0xE74C3C
BLUE = 0x3498DB
GOLD = 0xF1C40F
PURPLE = 0x9B59B6
SECRET = 0xE84393
DARK = 0x2C3F51


def coins(amount: int) -> str:
    return f"{config.COIN} {amount:,} {config.CURRENCY}"


def humanize(seconds: int) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes, secs = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {secs}s"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes}m"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h"


def base_embed(title: str, description: str | None = None, color: int = BLUE) -> discord.Embed:
    embed = discord.Embed(title=title, description=description, color=color)
    embed.set_footer(text="type /help for all commands")
    return embed


def success_embed(title: str, description: str) -> discord.Embed:
    return base_embed(title, description, GREEN)


def error_embed(description: str) -> discord.Embed:
    return base_embed("Nope", description, RED)


def loading_embed() -> discord.Embed:
    return discord.Embed(
        title="⏳ Loading database",
        description="Please wait till it loads...",
        color=GOLD,
    )


class _Pending:
    """A command Discord is still waiting on, so a slow one can answer early."""

    __slots__ = ("deferred", "done", "ephemeral", "lock", "placeholder", "started", "task")

    def __init__(self, started: float, ephemeral: bool) -> None:
        self.started = started
        self.lock = asyncio.Lock()
        self.done = asyncio.Event()
        self.ephemeral = ephemeral
        self.placeholder = False
        self.deferred = False
        self.task: asyncio.Task | None = None


_pending: dict[str, _Pending] = {}


def _token(interaction: discord.Interaction) -> str | None:
    return getattr(interaction, "token", None) or None


def watch_interaction(interaction: discord.Interaction) -> None:
    """Track a command so a slow one replies with a placeholder before Discord gives up."""
    token = _token(interaction)
    if not token or token in _pending:
        return
    command = getattr(interaction, "command", None)
    name = getattr(command, "qualified_name", None) or ""
    ephemeral = name in config.OWNER_COMMANDS or name.partition(" ")[0] in config.OWNER_COMMANDS
    pending = _Pending(time.monotonic(), ephemeral)
    _pending[token] = pending
    pending.task = asyncio.create_task(_watch(interaction, pending))


async def _watch(interaction: discord.Interaction, pending: _Pending) -> None:
    token = _token(interaction)
    try:
        await asyncio.sleep(config.SLOW_REPLY_AFTER)
        async with pending.lock:
            if not interaction.response.is_done():
                try:
                    await interaction.response.send_message(
                        embed=loading_embed(), ephemeral=pending.ephemeral
                    )
                except (discord.DiscordException, OSError, RuntimeError):
                    log.debug("Couldn't post the loading placeholder", exc_info=True)
                    return
                pending.placeholder = True
            if not pending.placeholder and not pending.deferred:
                return
        await asyncio.wait_for(pending.done.wait(), config.SLOW_REPLY_TTL)
    except TimeoutError:
        pass
    finally:
        if _pending.get(token) is pending:
            _pending.pop(token, None)


async def defer(interaction: discord.Interaction, *, ephemeral: bool = False) -> None:
    """Think about a slow command without racing the loading placeholder."""
    token = _token(interaction)
    pending = _pending.get(token) if token else None
    if pending is None:
        await interaction.response.defer(ephemeral=ephemeral)
        return
    async with pending.lock:
        pending.deferred = True
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=ephemeral)


async def _deliver(
    interaction: discord.Interaction,
    embed: discord.Embed | None,
    content: str | None,
    ephemeral: bool,
    view: discord.ui.View | None,
) -> None:
    kwargs: dict = {} if content is None else {"content": content}
    if embed is not None:
        kwargs["embed"] = embed
    if view is not None:
        kwargs["view"] = view
    if interaction.response.is_done():
        await interaction.followup.send(ephemeral=ephemeral, **kwargs)
    else:
        await interaction.response.send_message(ephemeral=ephemeral, **kwargs)


async def _drop_placeholder(interaction: discord.Interaction) -> None:
    try:
        await interaction.delete_original_response()
    except (discord.HTTPException, OSError):
        log.debug("Couldn't drop the loading placeholder", exc_info=True)


def _stamp(embed: discord.Embed, elapsed: float) -> None:
    note = f"took {elapsed:.1f} second(s) to output"
    existing = embed.footer.text
    embed.set_footer(text=f"{existing} • {note}" if existing else note)


async def send(
    interaction: discord.Interaction,
    embed: discord.Embed | None = None,
    *,
    content: str | None = None,
    ephemeral: bool = False,
    view: discord.ui.View | None = None,
) -> None:
    """Answer a command, taking the loading placeholder over when there is one."""
    token = _token(interaction)
    pending = _pending.get(token) if token else None
    if pending is None:
        await _deliver(interaction, embed, content, ephemeral, view)
        return

    elapsed = time.monotonic() - pending.started
    if embed is not None and elapsed >= config.SLOW_REPLY_AFTER:
        _stamp(embed, elapsed)

    try:
        async with pending.lock:
            if pending.placeholder and pending.ephemeral == ephemeral:
                await interaction.edit_original_response(content=content, embed=embed, view=view)
            else:
                if pending.placeholder:
                    pending.placeholder = False
                    await _drop_placeholder(interaction)
                await _deliver(interaction, embed, content, ephemeral, view)
    finally:
        if _pending.get(token) is pending:
            _pending.pop(token, None)
        pending.done.set()


async def deny(interaction: discord.Interaction, description: str) -> None:
    await send(interaction, error_embed(description), ephemeral=True)


def parse_amount(text: str, limit: int) -> int:
    """Parse ``all`` / ``half`` / ``1,500`` style amounts against a wallet limit.

    Raises ValueError with a message meant for the user.
    """
    raw = str(text).strip().lower().replace(",", "").replace(config.COIN, "").strip()
    if raw in {"all", "max", "everything"}:
        if limit <= 0:
            raise ValueError(f"You don't have any {config.CURRENCY} to work with.")
        return limit
    if raw == "half":
        if limit <= 0:
            raise ValueError(f"You don't have any {config.CURRENCY} to work with.")
        return max(1, limit // 2)
    if not raw.isdigit():
        raise ValueError(f"`{text}` isn't a valid amount. Use a number, `all` or `half`.")
    amount = int(raw)
    if amount <= 0:
        raise ValueError("Amount must be at least 1 bueb.")
    if amount > limit:
        raise ValueError(f"You only have **{limit:,}** {config.CURRENCY}.")
    return amount


async def jail_guard(interaction: discord.Interaction, row: dict, action: str) -> bool:
    """Returns True when the user may act; otherwise explains the jail sentence."""
    if mechanics.is_jailed(row):
        remaining = mechanics.jail_remaining(row)
        await deny(
            interaction,
            f"You're in jail for another **{humanize(remaining)}** - you can't `{action}` right now.\n"
            f"Try `/bustout`, `/bail` or a `🗝️ Lockpick`.",
        )
        return False
    return True


async def cooldown_guard(
    interaction: discord.Interaction,
    row: dict,
    key: str,
    cooldown: int,
    label: str,
) -> bool:
    remaining = mechanics.cooldown_remaining(row, key, cooldown)
    if remaining > 0:
        await deny(interaction, f"{label} is on cooldown for **{humanize(remaining)}**.")
        return False
    return True
