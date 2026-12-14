"""The /gamble command - roll high, win big, lose everything."""

import asyncio

import discord
from discord import app_commands
from discord.ext import commands

import mechanics
from utils import (
    GOLD,
    GREEN,
    RED,
    base_embed,
    coins,
    deny,
    parse_amount,
    send,
)

ROLLING_TEXT = "🎲 **{name}** rolls the dice...\n`{bar}`"


class Gambling(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @property
    def db(self):
        return self.bot.db

    @app_commands.command(name="gamble", description="Bet buebs on a 1-100 roll: 5x jackpot, 2x win")
    @app_commands.describe(amount="A number, 'all' or 'half' - minimum 10 buebs")
    async def gamble(self, interaction: discord.Interaction, amount: str) -> None:
        user_id = interaction.user.id

        row = await self.db.get_user(user_id)

        limit = min(row["cash"], mechanics.GAMBLE_MAX)
        try:
            stake = parse_amount(amount, limit)
        except ValueError as exc:
            await deny(interaction, str(exc))
            return
        if stake < mechanics.GAMBLE_MIN:
            await deny(interaction, f"Minimum bet is {coins(mechanics.GAMBLE_MIN)}.")
            return

        lucky = row["luck_charges"] > 0
        rigged = row["rigged_gamble"] > 0
        extra: dict[str, int] = {}
        if lucky:
            extra["luck_charges"] = row["luck_charges"] - 1
        if rigged:
            extra["rigged_gamble"] = 0
        await self.db.adjust(user_id, cash=-stake, **extra)

        await send(
            interaction,
            base_embed(
                "🎲 Rolling...",
                ROLLING_TEXT.format(name=interaction.user.display_name, bar="█" * 10)
                + ("\n🎲 Loaded Dice in play..." if rigged else ""),
                GOLD,
            ),
        )
        await asyncio.sleep(1.1)

        roll = mechanics.rigged_roll() if rigged else mechanics.gamble_roll()
        payout, result = mechanics.gamble_payout(stake, roll, lucky)
        new_row = await self.db.adjust(user_id, cash=payout)
        net = payout - stake

        bar = "█" * roll + "░" * (100 - roll)
        luck_note = "\n🍀 Lucky Charm used (charges left: **{}**)".format(max(0, new_row["luck_charges"])) if lucky else ""
        dice_note = "\n🎲 Loaded Dice spent - that roll was never in doubt" if rigged else ""

        if result == "jackpot":
            title = "🎰 JACKPOT!"
            color = GOLD
            blurb = f"**{roll}** on the nose - the machine goes wild! You won {coins(payout - stake)}."
        elif result == "win":
            title = "🎉 You won!"
            color = GREEN
            blurb = f"**{roll}** beat the house. You won {coins(payout - stake)}."
        else:
            title = "💸 You lost"
            color = RED
            threshold = mechanics.GAMBLE_WIN_THRESHOLD + (
                mechanics.GAMBLE_LUCK_BONUS if lucky else 0
            )
            blurb = (
                f"**{roll}** needed to be **{threshold}** or lower. You lost {coins(stake)}."
            )

        embed = base_embed(title, blurb + luck_note + dice_note, color)
        embed.add_field(name="Roll", value=f"`{bar}` **{roll}**", inline=False)
        embed.add_field(
            name="Wallet",
            value=f"{coins(new_row['cash'])} ({'+' if net >= 0 else ''}{net:,})",
            inline=False,
        )
        await interaction.edit_original_response(embed=embed)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Gambling(bot))
