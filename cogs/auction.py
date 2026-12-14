"""Player-run auctions: list an item, take bids, settle when the clock runs out."""

from __future__ import annotations

import asyncio
import logging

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

log = logging.getLogger("economy.auction")

MAX_BID = 1_000_000_000
MAX_DURATION = 10080
WATCH_INTERVAL = 5


def auction_line(auction: dict) -> str:
    meta = config.ITEMS.get(auction["item_id"])
    label = (
        f"{auction['qty']}x {meta['emoji']} {meta['name']}"
        if meta
        else f"{auction['qty']}x {auction['item_id']}"
    )
    return label


class Auction(commands.Cog):
    auction = app_commands.Group(
        name="auction",
        description="Sell items to the highest bidder",
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.watcher.start()

    def cog_unload(self) -> None:
        self.watcher.cancel()

    @property
    def db(self):
        return self.bot.db

    # ---------------------------------------------------------------- create

    @auction.command(name="create", description="Put your own items up for auction")
    @app_commands.describe(
        item="What to sell",
        qty="How many",
        starting_bid="Lowest bid you'll accept",
        duration="Minutes until the auction closes",
    )
    @app_commands.choices(
        item=[app_commands.Choice(name=f"{i['emoji']} {i['name']}", value=key) for key, i in config.ITEMS.items()]
    )
    async def create(
        self,
        interaction: discord.Interaction,
        item: app_commands.Choice[str],
        qty: app_commands.Range[int, 1, 10] = 1,
        starting_bid: app_commands.Range[int, 1, MAX_BID] = 1,
        duration: app_commands.Range[int, 1, MAX_DURATION] = 60,
    ) -> None:
        ends_at = mechanics.now_ts() + duration * 60
        try:
            auction = await self.db.create_auction(
                interaction.user.id,
                interaction.channel_id or 0,
                item.value,
                qty,
                starting_bid,
                ends_at,
            )
        except ValueError as exc:
            await deny(interaction, str(exc))
            return

        await send(
            interaction,
            success_embed(
                "🔨 Auction listed",
                f"**{auction_line(auction)}** is up as `#{auction['id']}`.\n"
                f"Starting bid {coins(starting_bid)} - closes in **{humanize(duration * 60)}**.\n"
                f"Take the lead with `/auction bid {auction['id']} <amount>`",
            ),
        )
        log.info("Auction #%s listed by %s: %s", auction["id"], interaction.user, auction_line(auction))

    # ---------------------------------------------------------------- list

    @auction.command(name="list", description="Show every auction that is still open")
    async def list_open(self, interaction: discord.Interaction) -> None:
        rows = await self.db.active_auctions()
        now = mechanics.now_ts()
        lines = []
        for row in rows:
            left = max(0, row["ends_at"] - now)
            if row["bidder_id"] is None:
                top = f"no bids yet (min {coins(row['starting_bid'])})"
            else:
                top = f"top bid {coins(row['current_bid'])} by <@{row['bidder_id']}>"
            clock = f"closes in **{humanize(left)}**" if left else "closing now"
            lines.append(
                f"`#{row['id']}` **{auction_line(row)}** - {top} - {clock} - seller <@{row['seller_id']}>"
            )
        if not lines:
            await deny(interaction, "Nobody is auctioning anything right now. Be the first with `/auction create`.")
            return
        await send(interaction, base_embed("🔨 Open auctions", "\n".join(lines), GOLD))

    # ---------------------------------------------------------------- bid

    @auction.command(name="bid", description="Bid buebs on an open auction")
    @app_commands.describe(auction="The auction number from /auction list", amount="How many buebs you put up")
    async def bid(
        self,
        interaction: discord.Interaction,
        auction: app_commands.Range[int, 1, 1_000_000],
        amount: app_commands.Range[int, 1, MAX_BID],
    ) -> None:
        try:
            row = await self.db.bid_auction(auction, interaction.user.id, amount)
        except ValueError as exc:
            await deny(interaction, str(exc))
            return

        left = max(0, row["ends_at"] - mechanics.now_ts())
        await send(
            interaction,
            success_embed(
                "🔨 Bid placed",
                f"You're the top bidder on `#{row['id']}` (**{auction_line(row)}**) with {coins(amount)}.\n"
                f"Closes in **{humanize(left)}** - anyone can outbid you until then.",
            ),
        )
        log.info("Auction #%s bid by %s: %s", row["id"], interaction.user, amount)

    # ---------------------------------------------------------------- cancel

    @auction.command(name="cancel", description="Call off your own auction before anyone bids")
    @app_commands.describe(auction="The auction number to cancel")
    async def cancel(
        self,
        interaction: discord.Interaction,
        auction: app_commands.Range[int, 1, 1_000_000],
    ) -> None:
        try:
            row = await self.db.cancel_auction(auction, interaction.user.id)
        except ValueError as exc:
            await deny(interaction, str(exc))
            return

        await send(
            interaction,
            success_embed(
                "🔨 Auction cancelled",
                f"`#{row['id']}` is off - **{auction_line(row)}** went back into your inventory.",
            ),
        )
        log.info("Auction #%s cancelled by %s", row["id"], interaction.user)

    # ---------------------------------------------------------------- settle

    @tasks.loop(seconds=WATCH_INTERVAL)
    async def watcher(self) -> None:
        await self._settle_due()

    async def _settle_due(self) -> int:
        due = await self.db.due_auctions(mechanics.now_ts())
        settled = 0
        for auction in due:
            row = await self.db.settle_auction(auction["id"])
            if row is not None:
                await self._announce(row)
                settled += 1
        return settled

    @watcher.before_loop
    async def before_watcher(self) -> None:
        while not self.bot.is_ready():
            await asyncio.sleep(1)

    @watcher.error
    async def on_watcher_error(self, error: Exception) -> None:
        log.error("Auction watcher failed: %s", error, exc_info=error)

    async def _announce(self, auction: dict) -> None:
        seller = f"<@{auction['seller_id']}>"
        if auction["bidder_id"] is not None:
            embed = base_embed(
                "🔨 Auction closed",
                f"**{auction_line(auction)}** went to <@{auction['bidder_id']}> for "
                f"{coins(auction['current_bid'])}.\nSeller: {seller}",
                GREEN,
            )
        else:
            embed = base_embed(
                "⌛ Auction closed",
                f"Nobody bid on **{auction_line(auction)}** - it went back to {seller}.",
                RED,
            )

        channel = await self._channel(auction["channel_id"])
        if channel is None:
            log.info("No channel to announce auction #%s in", auction["id"])
            return
        try:
            await channel.send(embed=embed)
        except (discord.HTTPException, OSError):
            log.warning("Could not announce auction #%s", auction["id"])

    async def _channel(self, channel_id: int):
        channel = self.bot.get_channel(channel_id)
        if channel is not None:
            return channel
        try:
            return await self.bot.fetch_channel(channel_id)
        except (discord.HTTPException, OSError, AttributeError):
            return None


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Auction(bot))
