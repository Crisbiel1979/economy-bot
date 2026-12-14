"""Robberies, crimes, heists and the jail system (with a bust-out minigame)."""

import asyncio
import random
import sqlite3

import discord
from discord import app_commands
from discord.ext import commands

import config
import mechanics
from utils import (
    BLUE,
    GOLD,
    GREEN,
    RED,
    base_embed,
    coins,
    cooldown_guard,
    defer,
    deny,
    humanize,
    jail_guard,
    loading_embed,
    send,
    success_embed,
)

CRIME_CHOICES = [
    app_commands.Choice(name=f"{c['emoji']} {c['name']} ({int(c['chance'] * 100)}%)", value=key)
    for key, c in mechanics.CRIMES.items()
]
HEIST_CHOICES = [
    app_commands.Choice(name=f"{h['emoji']} {h['name']} ({int(h['chance'] * 100)}%)", value=key)
    for key, h in mechanics.HEISTS.items()
]


class BustoutView(discord.ui.View):
    """Pick the one pipe that leads out of your cell."""

    def __init__(self, bot: commands.Bot, owner_id: int) -> None:
        super().__init__(timeout=60)
        self.bot = bot
        self.owner_id = owner_id
        self.correct = random.choice(("A", "B", "C"))
        self.done = False
        self.message: discord.Message | None = None

    def _disable_all(self) -> None:
        for child in self.children:
            child.disabled = True  # type: ignore[attr-defined]

    async def _answer(self, interaction: discord.Interaction, embed: discord.Embed) -> None:
        """The click already spent the interaction's first response, so edit the message."""
        if self.message is None:
            await interaction.edit_original_response(embed=embed, view=self)
            return
        await self.message.edit(embed=embed, view=self)

    async def _guess(self, interaction: discord.Interaction, letter: str) -> None:
        if self.done:
            await interaction.response.send_message("It's over - grab your buebs.", ephemeral=True)
            return
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("This is someone else's jailbreak.", ephemeral=True)
            return

        self.done = True
        self._disable_all()
        await interaction.response.edit_message(embed=loading_embed(), view=self)

        try:
            await self._resolve(interaction, letter)
        except (sqlite3.Error, RuntimeError, OSError) as exc:
            await self._answer(
                interaction,
                base_embed("❌ That didn't go through", f"The database said: {exc}", RED),
            )
            self.stop()

    async def _resolve(self, interaction: discord.Interaction, letter: str) -> None:
        """Read the sentence, play out the pick and put the outcome on the message."""
        row = await self.bot.db.get_user(self.owner_id)

        if not mechanics.is_jailed(row):
            await self._answer(
                interaction,
                base_embed("Already free", "You're not in jail anymore.", BLUE),
            )
            self.stop()
            return

        if letter == self.correct:
            await self.bot.db.update_user(self.owner_id, jailed_until=0)
            await self._answer(
                interaction,
                success_embed(
                    "Jailbreak!",
                    f"You squeezed through **Pipe {letter}** and hit open air. 🌬️",
                ),
            )
            self.stop()
            return

        remaining = mechanics.jail_remaining(row) + mechanics.BUSTOUT_FAIL_EXTRA
        await self.bot.db.update_user(
            self.owner_id,
            jailed_until=mechanics.now_ts() + remaining,
        )
        await self._answer(
            interaction,
            base_embed(
                "Wrong pipe",
                f"**Pipe {letter}** just leads to the boiler room. The guards add "
                f"**{mechanics.BUSTOUT_FAIL_EXTRA}s** - {humanize(remaining)} left.\n"
                f"That was your one pick - run `/bustout` again if you fancy another go.",
                RED,
            ),
        )
        self.stop()

    @discord.ui.button(label="Pipe A", style=discord.ButtonStyle.secondary, custom_id="bustout:A")
    async def pipe_a(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._guess(interaction, "A")

    @discord.ui.button(label="Pipe B", style=discord.ButtonStyle.secondary, custom_id="bustout:B")
    async def pipe_b(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._guess(interaction, "B")

    @discord.ui.button(label="Pipe C", style=discord.ButtonStyle.secondary, custom_id="bustout:C")
    async def pipe_c(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._guess(interaction, "C")

    async def on_timeout(self) -> None:
        if self.done or self.message is None:
            return
        self._disable_all()
        try:
            await self.message.edit(
                embed=base_embed("Bust-out failed", "The guards caught you tinkering. Time's up.", RED),
                view=self,
            )
        except discord.HTTPException:
            pass


class Crime(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @property
    def db(self):
        return self.bot.db

    # ---------------------------------------------------------------- helpers

    async def _sentence(
        self,
        interaction: discord.Interaction,
        row: dict,
        jail_seconds: int,
        fine: int,
    ) -> tuple[int, int, int]:
        """Pay what you can, jail the rest. Returns (paid, jail_total, strikes)."""
        paid = min(row["cash"], fine)
        unpaid = fine - paid
        jail_total = mechanics.next_jail_time(
            row["jailed_until"], jail_seconds + mechanics.unpaid_fine_jail(unpaid)
        )
        strikes = min(row["jail_strikes"] + 1, mechanics.MAX_STRIKES)
        await self.db.adjust(
            interaction.user.id,
            cash=-paid,
            jailed_until=jail_total,
            jail_strikes=strikes,
        )
        return paid, jail_total, strikes

    def _jail_embed(self, title: str, description: str, jail_total: int, strikes: int) -> discord.Embed:
        embed = base_embed(title, description, RED)
        embed.add_field(name="Sentence", value=f"⛓️ **{humanize(max(0, jail_total - mechanics.now_ts()))}**", inline=True)
        embed.add_field(name="Strikes", value=f"**{strikes}/{mechanics.MAX_STRIKES}**", inline=True)
        embed.add_field(name="Bail", value=coins(mechanics.bail_cost(strikes)), inline=True)
        embed.add_field(
            name="Get out",
            value="`/bustout` (skill check) - `/bail` (pay) - `🗝️ Lockpick` (/use)",
            inline=False,
        )
        return embed

    async def _dm(self, target: discord.User, embed: discord.Embed) -> None:
        try:
            await target.send(embed=embed)
        except (discord.Forbidden, discord.HTTPException, ValueError):
            pass

    @staticmethod
    def _weapon_note(weapon: dict) -> str:
        if weapon["broke"]:
            return f"\n💥 Your **{weapon['name']}** jammed and blew up."
        if weapon["reloading"]:
            return f"\n🔁 Your **{weapon['name']}** is empty - reloading for {humanize(mechanics.AK47_RELOAD)}."
        if weapon["bonus"]:
            return f"\n🔫 Your **{weapon['name']}** helped: +{round(weapon['bonus'] * 100)}% success chance."
        return ""

    # ---------------------------------------------------------------- crime

    @app_commands.command(name="crime", description="Commit a crime for a big payday - or get caught")
    @app_commands.describe(crime="Which crime to pull off")
    @app_commands.choices(crime=CRIME_CHOICES)
    async def crime(self, interaction: discord.Interaction, crime: app_commands.Choice[str]) -> None:
        row = await self.db.get_user(interaction.user.id)
        if not await jail_guard(interaction, row, "crime"):
            return
        if not await cooldown_guard(interaction, row, "last_crime", config.CRIME_COOLDOWN, "/crime"):
            return

        key = crime.value
        meta = mechanics.CRIMES[key]
        weapon = await self.db.fire_weapon(interaction.user.id)
        note = self._weapon_note(weapon)
        outcome = mechanics.crime_outcome(key, bonus=weapon["bonus"])

        if outcome["success"]:
            new_row = await self.db.adjust(
                interaction.user.id,
                cash=outcome["payout"],
                last_crime=mechanics.now_ts(),
            )
            embed = success_embed(
                f"{meta['emoji']} {meta['name']}",
                f"It went clean. You walked away with {coins(outcome['payout'])}.\n"
                f"Wallet: **{new_row['cash']:,}**{note}",
            )
            await send(interaction, embed)
            return

        await self.db.update_user(interaction.user.id, last_crime=mechanics.now_ts())
        paid, jail_total, strikes = await self._sentence(
            interaction, row, outcome["jail"], outcome["fine"]
        )
        embed = self._jail_embed(
            f"{meta['emoji']} {meta['name']}",
            f"Caught red-handed. Fine: {coins(outcome['fine'])} "
            f"(paid {coins(paid)}{', ' + coins(outcome['fine'] - paid) + ' unpaid' if paid < outcome['fine'] else ''}).{note}",
            jail_total,
            strikes,
        )
        await send(interaction, embed)

    # ---------------------------------------------------------------- heist

    @app_commands.command(name="heist", description="Plan a heist: huge payout, long prison term")
    @app_commands.describe(target="Which place to hit")
    @app_commands.choices(target=HEIST_CHOICES)
    async def heist(self, interaction: discord.Interaction, target: app_commands.Choice[str]) -> None:
        row = await self.db.get_user(interaction.user.id)
        if not await jail_guard(interaction, row, "heist"):
            return
        if not await cooldown_guard(interaction, row, "last_heist", config.HEIST_COOLDOWN, "/heist"):
            return

        key = target.value
        meta = mechanics.HEISTS[key]
        await defer(interaction)

        steps = [
            "casing the entrance",
            "cutting the alarm wires",
            "cracking the safe",
            "loading the van",
        ]
        for step in steps:
            await interaction.edit_original_response(
                embed=base_embed(
                    f"{meta['emoji']} {meta['name']}",
                    f"**{interaction.user.display_name}** is {step}...",
                    GOLD,
                )
            )
            await asyncio.sleep(meta["delay"] / len(steps))

        weapon = await self.db.fire_weapon(interaction.user.id)
        note = self._weapon_note(weapon)
        outcome = mechanics.heist_outcome(key, bonus=weapon["bonus"])
        await self.db.update_user(interaction.user.id, last_heist=mechanics.now_ts())

        if outcome["success"]:
            new_row = await self.db.adjust(
                interaction.user.id, cash=outcome["payout"]
            )
            await interaction.edit_original_response(
                embed=success_embed(
                    f"{meta['emoji']} Clean getaway!",
                    f"The crew split {coins(outcome['payout'])} - your cut.\n"
                    f"Wallet: **{new_row['cash']:,}**{note}",
                )
            )
            return

        paid, jail_total, strikes = await self._sentence(
            interaction, row, outcome["jail"], outcome["fine"]
        )
        await interaction.edit_original_response(
            embed=self._jail_embed(
                f"{meta['emoji']} The heist went sideways",
                f"Sirens everywhere. Fine: {coins(outcome['fine'])} (paid {coins(paid)}).{note}",
                jail_total,
                strikes,
            )
        )

    # ---------------------------------------------------------------- rob

    @app_commands.command(name="rob", description="Rob another user's wallet")
    @app_commands.describe(user="The poor soul to rob")
    async def rob(self, interaction: discord.Interaction, user: discord.User) -> None:

        if user.id == interaction.user.id:
            await deny(interaction, "Robbing yourself isn't a crime, it's just confusing.")
            return
        if user.bot:
            await deny(interaction, "Bots keep their money in the cloud.")
            return

        attacker_id = interaction.user.id
        attacker = await self.db.get_user(attacker_id)
        if not await jail_guard(interaction, attacker, "rob"):
            return
        if not await cooldown_guard(interaction, attacker, "last_rob", config.ROB_COOLDOWN, "/rob"):
            return

        victim = await self.db.get_user(user.id)
        if victim["cash"] < mechanics.ROB_MIN_VICTIM_CASH:
            await deny(
                interaction,
                f"{user.mention} only has {coins(victim['cash'])} - not worth the risk "
                f"(minimum {coins(mechanics.ROB_MIN_VICTIM_CASH)}).",
            )
            return

        await self.db.update_user(attacker_id, last_rob=mechanics.now_ts())

        # Body armor auto-equips and eats the attempt.
        if await self.db.get_item_qty(user.id, "body_armor") > 0:
            await self.db.remove_item(user.id, "body_armor", 1)
            embed = base_embed(
                "🦺 They were armored",
                f"{user.mention} was wearing body armor. It cracked, you panicked and ran.\n"
                f"Your `/rob` cooldown has started.",
                BLUE,
            )
            await send(interaction, embed)
            await self._dm(
                user,
                base_embed("Someone tried to rob you", f"{interaction.user} bounced off your body armor.", GOLD),
            )
            return

        weapon = await self.db.fire_weapon(attacker_id)
        note = self._weapon_note(weapon)
        chance = mechanics.rob_chance(
            attacker["cash"],
            attacker["bank"],
            victim["cash"],
            victim["bank"],
            mechanics.is_jailed(victim),
            bonus=weapon["bonus"],
        )
        roll = random.random()
        if roll < chance:
            take = mechanics.rob_take(victim["cash"])
            vaulted = await self.db.get_item_qty(user.id, "vault") > 0
            if vaulted:
                await self.db.remove_item(user.id, "vault", 1)
                take = max(1, take // 2)

            await self.db.adjust(user.id, cash=-take)
            new_attacker = await self.db.adjust(attacker_id, cash=take)

            embed = success_embed(
                "😎 Clean getaway",
                f"You slipped behind {user.mention} and made off with {coins(take)}"
                + (" (their vault halved it)." if vaulted else ".")
                + f"\nChance was **{int(chance * 100)}%** | Wallet: **{new_attacker['cash']:,}**{note}",
            )
            await send(interaction, embed)
            await self._dm(
                user,
                base_embed(
                    "You got robbed",
                    f"{interaction.user} stole {coins(take)} from your wallet while you weren't looking.",
                    RED,
                ),
            )
            return

        fine = mechanics.rob_fail_fine(attacker["cash"])
        jail_seconds = mechanics.rob_fail_jail()
        paid, jail_total, strikes = await self._sentence(interaction, attacker, jail_seconds, fine)
        embed = self._jail_embed(
            "🚨 You got caught",
            f"{user.mention} shouted for help and you tripped over a bin. "
            f"Fine: {coins(fine)} (paid {coins(paid)}). Chance was **{int(chance * 100)}%**.{note}",
            jail_total,
            strikes,
        )
        await send(interaction, embed)
        await self._dm(
            user,
            base_embed("Someone tried to rob you", f"{interaction.user} tried to rob you and got arrested.", GREEN),
        )

    # ---------------------------------------------------------------- jail

    @app_commands.command(name="jail", description="Check your sentence and how to get out")
    async def jail(self, interaction: discord.Interaction) -> None:
        row = await self.db.get_user(interaction.user.id)

        if not mechanics.is_jailed(row):
            embed = base_embed(
                "🔓 Free as a bird",
                f"You're not in jail. Strikes: **{row['jail_strikes']}/{mechanics.MAX_STRIKES}**.\n"
                "Keep committing `/crime` and `/heist` and that may change.",
                GREEN,
            )
            await send(interaction, embed)
            return

        remaining = mechanics.jail_remaining(row)
        embed = base_embed(
            "⛓️ Behind bars",
            f"**{humanize(remaining)}** left on your sentence.\n"
            f"Strikes: **{row['jail_strikes']}/{mechanics.MAX_STRIKES}** | "
            f"Bail: {coins(mechanics.bail_cost(row['jail_strikes']))}",
            RED,
        )
        embed.add_field(
            name="Your options",
            value="`/bustout` - a pipe-picking skill check (free)\n"
            f"`/bail` - pay {coins(mechanics.bail_cost(row['jail_strikes']))}\n"
            "`/use lockpick` - instant escape if you own one",
            inline=False,
        )
        await send(interaction, embed)

    @app_commands.command(name="bustout", description="Free yourself with a quick skill check")
    async def bustout(self, interaction: discord.Interaction) -> None:
        row = await self.db.get_user(interaction.user.id)
        if not mechanics.is_jailed(row):
            await deny(interaction, "You're not in jail - nothing to bust out of.")
            return

        view = BustoutView(self.bot, interaction.user.id)
        embed = base_embed(
            "🚿 The showers",
            "Three pipes line the wall. One leads to freedom, two lead to trouble.\n"
            "You get **one pick** - wrong pipe = **+45s** on your sentence. "
            f"Choose carefully, {interaction.user.mention}.",
            BLUE,
        )
        await send(interaction, embed, view=view)
        view.message = await interaction.original_response()

    @app_commands.command(name="bail", description="Pay your way out of jail")
    async def bail(self, interaction: discord.Interaction) -> None:
        row = await self.db.get_user(interaction.user.id)
        if not mechanics.is_jailed(row):
            await deny(interaction, "You're not in jail.")
            return

        cost = mechanics.bail_cost(row["jail_strikes"])
        if row["cash"] < cost:
            await deny(
                interaction,
                f"Bail is {coins(cost)} and you only have {coins(row['cash'])}. "
                "Try `/bustout` instead.",
            )
            return

        await self.db.adjust(
            interaction.user.id,
            cash=-cost,
            jailed_until=0,
        )
        await send(
            interaction,
            success_embed("Released", f"You paid {coins(cost)} and walked out the front door. 🚪"),
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Crime(bot))
