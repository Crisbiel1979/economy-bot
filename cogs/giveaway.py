"""Giveaways: raffle off buebs, items or made-up prizes behind one button."""

from __future__ import annotations

import asyncio
import logging
import random

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config
import mechanics
from utils import (
    GOLD,
    GREEN,
    RED,
    base_embed,
    coins,
    deny,
    humanize,
    send,
    success_embed,
)

log = logging.getLogger("economy.giveaway")

MAX_PRIZE = 1_000_000_000
MAX_DURATION = 10080
MAX_WINNERS = 5
MAX_LABEL = 200
WATCH_INTERVAL = 5
REPAIR_EVERY = 12
ENTER_CUSTOM_ID = "giveaway:enter"


def prize_line(row: dict) -> str:
    if row["kind"] == "coins":
        return coins(row["amount"])
    if row["kind"] == "item":
        meta = config.ITEMS.get(row["item_id"])
        label = f"{meta['emoji']} {meta['name']}" if meta else row["item_id"]
        return f"{row['qty']}x {label}"
    return row["prize_text"]


def giveaway_embed(row: dict, entries: int) -> discord.Embed:
    left = max(0, row["ends_at"] - mechanics.now_ts())
    embed = base_embed(f"🎉 Giveaway #{row['id']}", color=GOLD)
    embed.add_field(name="Prize", value=prize_line(row), inline=False)
    embed.add_field(name="Hosted by", value=f"<@{row['host_id']}>", inline=True)
    embed.add_field(name="Winners", value=f"**{row['winners']}**", inline=True)
    embed.add_field(name="Draws in", value=f"**{humanize(left)}** (<t:{row['ends_at']}:R>)", inline=True)
    embed.add_field(name="Entrants", value=f"**{entries}** - hit **Enter** below", inline=False)
    return embed


class EnterButton(discord.ui.Button):
    """The Enter button; carries the giveaway number when it sits in a list."""

    def __init__(self, giveaway_id: int | None = None) -> None:
        custom_id = ENTER_CUSTOM_ID if giveaway_id is None else f"{ENTER_CUSTOM_ID}:{giveaway_id}"
        label = "🎉 Enter" if giveaway_id is None else f"🎉 Enter #{giveaway_id}"
        super().__init__(label=label, style=discord.ButtonStyle.success, custom_id=custom_id)
        self.giveaway_id = giveaway_id

    async def callback(self, interaction: discord.Interaction) -> None:
        view: EnterGiveaway | EnterButtons = self.view
        await view.cog.handle_enter(interaction, self.giveaway_id)


class EnterGiveaway(discord.ui.View):
    """One persistent button, shared by every giveaway message the bot has posted."""

    def __init__(self, cog: Giveaway) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.add_item(EnterButton())


class EnterButtons(discord.ui.View):
    """One Enter button per open giveaway, so /giveaway list can be joined from."""

    def __init__(self, cog: Giveaway, giveaway_ids) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        for giveaway_id in giveaway_ids:
            self.add_item(EnterButton(giveaway_id))


class Giveaway(commands.Cog):
    giveaway = app_commands.Group(
        name="giveaway",
        description="Raffle off buebs, items or nonsense",
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.view = EnterGiveaway(self)
        self.bot.add_view(self.view)
        self._ticks = 0
        self.watcher.start()

    def cog_unload(self) -> None:
        self.watcher.cancel()

    async def cog_load(self) -> None:
        for row in await self.db.open_giveaways():
            self.register_enter(row["id"])

    def register_enter(self, giveaway_id: int) -> None:
        """Keep /giveaway list buttons answering after a restart."""
        self.bot.add_view(EnterButtons(self, [giveaway_id]))

    @property
    def db(self):
        return self.bot.db

    # ---------------------------------------------------------------- start

    @giveaway.command(name="buebs", description="Raffle off some buebs")
    @app_commands.describe(
        amount="How many buebs the prize is worth",
        duration="Minutes until the draw",
        winners="How many winners to pick",
    )
    async def start_coins(
        self,
        interaction: discord.Interaction,
        amount: app_commands.Range[int, 1, MAX_PRIZE],
        duration: app_commands.Range[int, 1, MAX_DURATION] = 60,
        winners: app_commands.Range[int, 1, MAX_WINNERS] = 1,
    ) -> None:
        await self._start(interaction, "coins", amount=amount, duration=duration, winners=winners)

    @giveaway.command(name="item", description="Raffle off items from your inventory")
    @app_commands.describe(
        item="What to give away",
        qty="How many",
        duration="Minutes until the draw",
        winners="How many winners to pick",
    )
    @app_commands.choices(
        item=[app_commands.Choice(name=f"{i['emoji']} {i['name']}", value=key) for key, i in config.ITEMS.items()]
    )
    async def start_item(
        self,
        interaction: discord.Interaction,
        item: app_commands.Choice[str],
        qty: app_commands.Range[int, 1, 100] = 1,
        duration: app_commands.Range[int, 1, MAX_DURATION] = 60,
        winners: app_commands.Range[int, 1, MAX_WINNERS] = 1,
    ) -> None:
        await self._start(
            interaction, "item", item_id=item.value, qty=qty, duration=duration, winners=winners
        )

    @giveaway.command(name="custom", description="Raffle off anything you can put into words")
    @app_commands.describe(
        prize="What the winner gets, e.g. '1 air particle'",
        duration="Minutes until the draw",
        winners="How many winners to pick",
    )
    async def start_custom(
        self,
        interaction: discord.Interaction,
        prize: app_commands.Range[str, 1, MAX_LABEL],
        duration: app_commands.Range[int, 1, MAX_DURATION] = 60,
        winners: app_commands.Range[int, 1, MAX_WINNERS] = 1,
    ) -> None:
        await self._start(interaction, "custom", prize_text=prize.strip(), duration=duration, winners=winners)

    async def _start(
        self,
        interaction: discord.Interaction,
        kind: str,
        *,
        duration: int,
        winners: int,
        amount: int = 0,
        item_id: str = "",
        qty: int = 0,
        prize_text: str = "",
    ) -> None:
        if interaction.guild_id is None:
            await deny(interaction, "Giveaways need a server to draw the winner in.")
            return
        if kind == "coins" and amount < winners:
            await deny(
                interaction,
                f"Split {winners} ways that's under 1 {config.CURRENCY} each - lower the winner count.",
            )
            return
        if kind == "item" and qty < winners:
            await deny(interaction, "There aren't enough of those to go around - lower the winner count.")
            return

        ends_at = mechanics.now_ts() + duration * 60
        try:
            row = await self.db.create_giveaway(
                interaction.user.id,
                interaction.channel_id or 0,
                kind,
                amount=amount,
                item_id=item_id,
                qty=qty,
                prize_text=prize_text,
                winners=winners,
                ends_at=ends_at,
            )
        except ValueError as exc:
            await deny(interaction, str(exc))
            return

        try:
            await send(interaction, giveaway_embed(row, 0), view=self.view)
            message = await interaction.original_response()
        except (discord.HTTPException, OSError):
            await self.db.cancel_giveaway(row["id"], row["host_id"])
            await deny(
                interaction,
                "I can't post here - let me send messages in this channel and try again.",
            )
            return
        await self.db.set_giveaway_message(row["id"], message.id)
        self.register_enter(row["id"])

        log.info("Giveaway #%s opened by %s: %s", row["id"], interaction.user, prize_line(row))

    # ---------------------------------------------------------------- list

    @giveaway.command(name="list", description="Show every giveaway that is still open")
    async def list_open(self, interaction: discord.Interaction) -> None:
        now = mechanics.now_ts()
        rows = await self.db.open_giveaways()
        lines = []
        for row in rows:
            left = max(0, row["ends_at"] - now)
            entries = len(await self.db.giveaway_entries(row["id"]))
            lines.append(
                f"`#{row['id']}` **{prize_line(row)}** - {entries} entered - "
                f"draws in **{humanize(left)}** - host <@{row['host_id']}>"
            )
        if not lines:
            await deny(interaction, "No giveaway is open right now. Start one with `/giveaway buebs`.")
            return
        await send(
            interaction,
            base_embed("🎉 Open giveaways", "\n".join(lines), GOLD),
            view=EnterButtons(self, [row["id"] for row in rows]),
        )

    # ---------------------------------------------------------------- cancel

    @giveaway.command(name="cancel", description="Call off your own giveaway and take the prize back")
    @app_commands.describe(giveaway="The giveaway number from /giveaway list")
    async def cancel(
        self,
        interaction: discord.Interaction,
        giveaway: app_commands.Range[int, 1, 1_000_000],
    ) -> None:
        try:
            row = await self.db.cancel_giveaway(giveaway, interaction.user.id)
        except ValueError as exc:
            await deny(interaction, str(exc))
            return

        await self._edit_message(
            row,
            base_embed(
                "🚫 Giveaway cancelled",
                f"`#{row['id']}` was called off - **{prize_line(row)}** went back to <@{row['host_id']}>.",
                RED,
            ),
        )
        log.info("Giveaway #%s cancelled by %s", row["id"], interaction.user)
        await send(
            interaction,
            success_embed(
                "🚫 Giveaway cancelled",
                f"`#{row['id']}` is off - **{prize_line(row)}** went back into your hands.",
            ),
        )

    # ---------------------------------------------------------------- enter

    async def handle_enter(self, interaction: discord.Interaction, giveaway_id: int | None = None) -> None:
        message = interaction.message
        if giveaway_id is not None:
            row = await self.db.get_giveaway(giveaway_id)
            if row is not None and row["status"] != "open":
                row = None
        elif message is not None:
            row = await self.db.giveaway_by_message(message.id)
        else:
            row = None
        if row is None:
            await self._reply(interaction, "That giveaway is over.")
            return
        if interaction.user.bot:
            await self._reply(interaction, "Bots don't get to enter raffles.")
            return
        if row["host_id"] == interaction.user.id:
            await self._reply(interaction, "You're hosting this one - you can't win your own giveaway.")
            return

        try:
            count = await self.db.enter_giveaway(row["id"], interaction.user.id)
        except ValueError as exc:
            await self._reply(interaction, str(exc))
            return

        log.info("Giveaway #%s entered by %s (%d entrant(s))", row["id"], interaction.user, count)
        await self._reply(interaction, f"🎉 You're in! **{count}** entered so far.")
        await self._refresh(row, count)

    @staticmethod
    async def _reply(interaction: discord.Interaction, content: str) -> None:
        if interaction.response.is_done():
            await interaction.followup.send(content, ephemeral=True)
        else:
            await interaction.response.send_message(content, ephemeral=True)

    async def _refresh(self, row: dict, entries: int) -> None:
        message = await self._message(row)
        if message is None:
            return
        try:
            await message.edit(embed=giveaway_embed(row, entries))
        except (discord.HTTPException, OSError):
            pass

    # ---------------------------------------------------------------- settle

    @tasks.loop(seconds=WATCH_INTERVAL)
    async def watcher(self) -> None:
        await self._draw_due()
        self._ticks += 1
        if self._ticks % REPAIR_EVERY == 0:
            await self._repair_messages()

    async def _draw_due(self) -> int:
        drawn = 0
        for row in await self.db.due_giveaways(mechanics.now_ts()):
            if await self._draw(row):
                drawn += 1
        return drawn

    async def _draw(self, row: dict) -> bool:
        """Pick the winners for one finished giveaway and announce them."""
        entrants = [user_id for user_id in await self.db.giveaway_entries(row["id"])]
        entrants = [user_id for user_id in entrants if user_id != row["host_id"]]
        winners = random.sample(entrants, min(row["winners"], len(entrants)))
        drawn = await self.db.draw_giveaway(row["id"], winners)
        if drawn is None:
            return False
        log.info("Giveaway #%s drawn: %d winner(s)", drawn["id"], len(winners))
        await self._announce(drawn, winners)
        return True

    async def _announce(self, row: dict, winners: list[int]) -> None:
        host = f"<@{row['host_id']}>"
        if winners:
            mentions = ", ".join(f"<@{user_id}>" for user_id in winners)
            embed = base_embed(
                "🎉 Giveaway drawn",
                f"**{prize_line(row)}** went to {mentions}!\nHosted by {host}",
                GREEN,
            )
        else:
            embed = base_embed(
                "⌛ Giveaway drawn",
                f"Nobody entered **{prize_line(row)}** - it went back to {host}.",
                RED,
            )

        channel = await self._channel(row["channel_id"])
        if channel is None:
            log.info("No channel to announce giveaway #%s in", row["id"])
            return
        reference = await self._message(row)
        try:
            await channel.send(embed=embed, reference=reference)
        except (discord.HTTPException, OSError):
            log.warning("Could not announce giveaway #%s", row["id"])

    # ---------------------------------------------------------------- message

    async def _repair_messages(self) -> int:
        """Repost any giveaway whose announcement went missing."""
        repaired = 0
        for row in await self.db.open_giveaways():
            if not await self._message_missing(row):
                continue
            message = await self._post(row)
            if message is None:
                continue
            await self.db.set_giveaway_message(row["id"], message.id)
            repaired += 1
            log.info("Reposted the announcement for giveaway #%s", row["id"])
        return repaired

    async def _message_missing(self, row: dict) -> bool:
        channel = await self._channel(row["channel_id"])
        if channel is None:
            return False
        if not row["message_id"]:
            return True
        try:
            await channel.fetch_message(row["message_id"])
        except discord.NotFound:
            return True
        except (discord.HTTPException, OSError):
            return False
        return False

    async def _post(self, row: dict):
        channel = await self._channel(row["channel_id"])
        if channel is None:
            return None
        entries = len(await self.db.giveaway_entries(row["id"]))
        try:
            return await channel.send(embed=giveaway_embed(row, entries), view=self.view)
        except (discord.HTTPException, OSError):
            return None

    async def _message(self, row: dict):
        if not row["message_id"]:
            return None
        channel = await self._channel(row["channel_id"])
        if channel is None:
            return None
        try:
            return await channel.fetch_message(row["message_id"])
        except (discord.HTTPException, OSError):
            return None

    async def _edit_message(self, row: dict, embed: discord.Embed) -> None:
        message = await self._message(row)
        if message is None:
            return
        try:
            await message.edit(embed=embed, view=None)
        except (discord.HTTPException, OSError):
            pass

    async def _channel(self, channel_id: int):
        channel = self.bot.get_channel(channel_id)
        if channel is not None:
            return channel
        try:
            return await self.bot.fetch_channel(channel_id)
        except (discord.HTTPException, OSError, AttributeError):
            return None

    @watcher.before_loop
    async def before_watcher(self) -> None:
        while not self.bot.is_ready():
            await asyncio.sleep(1)

    @watcher.error
    async def on_watcher_error(self, error: Exception) -> None:
        log.error("Giveaway watcher failed: %s", error, exc_info=error)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Giveaway(bot))
