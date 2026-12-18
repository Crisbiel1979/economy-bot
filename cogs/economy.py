"""Wallet, bank, jobs, shop and leaderboard commands."""


import logging

import discord
from discord import app_commands
from discord.ext import commands

import config
import mechanics
from cogs.owner import allows_owner
from utils import (
    BLUE,
    GOLD,
    PURPLE,
    SECRET,
    base_embed,
    coins,
    cooldown_guard,
    defer,
    deny,
    humanize,
    jail_guard,
    parse_amount,
    send,
    success_embed,
)

log = logging.getLogger("economy.register")

FEATURE_PERMISSIONS: tuple[tuple[str, str], ...] = (
    ("send_messages", "the bot can't post in this channel"),
    ("embed_links", "embeds can't be posted here"),
    ("manage_roles", "the role commands won't work"),
    ("moderate_members", "the Timeout menu won't work"),
)


class Economy(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @property
    def db(self):
        return self.bot.db

    async def _row(self, user_id: int) -> dict:
        return await self.db.get_user(user_id)

    # ---------------------------------------------------------------- balance

    @app_commands.command(name="balance", description="Check a wallet, bank and net worth")
    @app_commands.describe(user="Whose balance to inspect (defaults to you)")
    async def balance(self, interaction: discord.Interaction, user: discord.User | None = None) -> None:
        target = user or interaction.user
        row = await self._row(target.id)
        net = row["cash"] + row["bank"]

        status = ""
        if mechanics.is_jailed(row):
            status = f"\n⛓️ In jail for **{humanize(mechanics.jail_remaining(row))}**"
        elif row["streak"] > 0:
            status = f"\n🔥 Daily streak: **{row['streak']}** day(s)"
        if row["luck_charges"] > 0:
            status += f"\n🍀 Lucky Charm charges: **{row['luck_charges']}**"
        if row["rigged_gamble"]:
            status += "\n🎲 Loaded Dice - your next gamble can't lose"
        if row["bait_charges"] > 0:
            status += f"\n🪱 Bait charges: **{row['bait_charges']}**"
        if row["fish_jackpot"]:
            status += "\n🐙 Kraken summoned - your next `/fish` is a jackpot"

        embed = base_embed(f"{target.display_name}'s money", color=BLUE)
        embed.set_thumbnail(url=target.display_avatar.url)
        embed.add_field(name="Wallet", value=coins(row["cash"]), inline=True)
        embed.add_field(name="Bank", value=coins(row["bank"]), inline=True)
        embed.add_field(name="Net worth", value=coins(net), inline=True)
        if status:
            embed.add_field(name="Status", value=status.strip(), inline=False)
        await send(interaction, embed)

    # ---------------------------------------------------------------- deposit

    @app_commands.command(name="deposit", description="Move buebs from your wallet into the bank")
    @app_commands.describe(amount="A number, 'all' or 'half'")
    async def deposit(self, interaction: discord.Interaction, amount: str) -> None:
        row = await self._row(interaction.user.id)
        try:
            value = parse_amount(amount, row["cash"])
        except ValueError as exc:
            await deny(interaction, str(exc))
            return
        raw_tax = mechanics.deposit_tax(row["bank"], value)
        vip = await self.db.get_item_qty(interaction.user.id, "vip_card") > 0
        tax = 0 if vip else raw_tax
        banked = value - tax
        await self.db.adjust(interaction.user.id, cash=-value, bank=banked)
        if tax:
            tax_line = (
                f"\n🏦 Bank tax ({int(mechanics.BANK_TAX_RATE * 100)}%): **-{coins(tax)}**"
            )
        elif vip and raw_tax:
            tax_line = "\n💳 VIP Card waived the bank tax."
        else:
            tax_line = ""
        await send(
            interaction,
            success_embed(
                "Banked",
                f"Deposited {coins(value)} into your bank.{tax_line}\nBank: **{row['bank'] + banked:,}**",
            ),
        )

    @app_commands.command(name="withdraw", description="Take buebs out of the bank")
    @app_commands.describe(amount="A number, 'all' or 'half'")
    async def withdraw(self, interaction: discord.Interaction, amount: str) -> None:
        row = await self._row(interaction.user.id)
        try:
            value = parse_amount(amount, row["bank"])
        except ValueError as exc:
            await deny(interaction, str(exc))
            return
        await self.db.adjust(interaction.user.id, cash=value, bank=-value)
        await send(
            interaction,
            success_embed("Withdrawn", f"Withdrew {coins(value)}.\nWallet: **{row['cash'] + value:,}**"),
        )

    # ---------------------------------------------------------------- pay

    @app_commands.command(name="pay", description="Send buebs to another user")
    @app_commands.describe(user="Who gets paid", amount="A number, 'all' or 'half'")
    async def pay(self, interaction: discord.Interaction, user: discord.User, amount: str) -> None:
        if user.id == interaction.user.id:
            await deny(interaction, "Paying yourself is just called holding onto your money.")
            return
        if user.bot:
            await deny(interaction, "Bots don't have pockets.")
            return

        row = await self._row(interaction.user.id)
        try:
            value = parse_amount(amount, row["cash"])
        except ValueError as exc:
            await deny(interaction, str(exc))
            return

        await self.db.transfer(interaction.user.id, user.id, value)
        embed = success_embed(
            "Payment sent",
            f"{interaction.user.mention} paid {coins(value)} to {user.mention}.",
        )
        await send(interaction, embed)

    # ---------------------------------------------------------------- daily

    @app_commands.command(name="daily", description="Claim your daily buebs and keep the streak alive")
    async def daily(self, interaction: discord.Interaction) -> None:
        row = await self._row(interaction.user.id)
        remaining = mechanics.cooldown_remaining(row, "last_daily", config.DAILY_COOLDOWN)
        if remaining > 0:
            await deny(interaction, f"Next daily claim in **{humanize(remaining)}**.")
            return

        streak = mechanics.streak_after(row["last_daily"], row["streak"], config.DAILY_STREAK_WINDOW)
        payout = mechanics.daily_payout(row["streak"])
        new_row = await self.db.adjust(
            interaction.user.id,
            cash=payout,
            last_daily=mechanics.now_ts(),
            streak=streak,
        )
        bonus = min(row["streak"], mechanics.DAILY_STREAK_CAP) * mechanics.DAILY_STREAK_BONUS
        embed = success_embed(
            "Daily claimed",
            f"You got {coins(payout)}"
            + (f"\n🔥 Streak bonus: **+{bonus:,}**" if bonus else "")
            + f"\nNew streak: **{streak}** day(s) | Wallet: **{new_row['cash']:,}**",
        )
        await send(interaction, embed)

    # ---------------------------------------------------------------- work

    @app_commands.command(name="work", description="Do a job and get paid")
    async def work(self, interaction: discord.Interaction) -> None:
        row = await self._row(interaction.user.id)
        if not await jail_guard(interaction, row, "work"):
            return
        if not await cooldown_guard(interaction, row, "last_work", config.WORK_COOLDOWN, "/work"):
            return

        title, payout, paid = mechanics.work_payout()
        new_row = await self.db.adjust(
            interaction.user.id,
            cash=payout,
            last_work=mechanics.now_ts(),
        )
        if paid:
            embed = success_embed(
                "Shift over",
                f"You worked as a **{title}** and earned {coins(payout)}.\n"
                f"Wallet: **{new_row['cash']:,}**",
            )
        else:
            embed = base_embed(
                "Shift over",
                f"You worked as a **{title}** and got sent home with nothing. "
                f"Better luck next shift - `/work` is ready again in "
                f"**{humanize(config.WORK_COOLDOWN)}**.",
                0xE67E22,
            )
        await send(interaction, embed)

    # ---------------------------------------------------------------- fish

    @app_commands.command(name="fish", description="Cast a line and reel in buebs, fish and gear")
    async def fish(self, interaction: discord.Interaction) -> None:
        user_id = interaction.user.id
        row = await self._row(user_id)
        if not await jail_guard(interaction, row, "fish"):
            return
        if not await cooldown_guard(interaction, row, "last_fish", config.FISH_COOLDOWN, "/fish"):
            return

        inventory = await self.db.get_inventory(user_id)
        net = inventory.get("fishing_net", 0) > 0
        trident = inventory.get("poseidon_trident", 0) > 0
        bait = row["bait_charges"] > 0
        jackpot = bool(row["fish_jackpot"])
        catch = mechanics.fish_catch(bait=bait, trident=trident, jackpot=jackpot)

        fields: dict[str, int] = {"last_fish": mechanics.now_ts()}
        if bait and not jackpot:
            fields["bait_charges"] = row["bait_charges"] - 1
        if jackpot:
            fields["fish_jackpot"] = 0

        if not catch["caught"]:
            await self.db.update_user(user_id, **fields)
            embed = base_embed(
                "🎣 Nothing on the hook",
                "An old boot surfaces, then slips back under. Try again in "
                f"**{humanize(config.FISH_COOLDOWN)}**.",
                GOLD,
            )
            await send(interaction, embed)
            return

        payout = mechanics.fish_payout(catch["coins"], net=net, trident=trident)
        dropped = mechanics.fish_item_drop(trident=trident)
        new_row = await self.db.adjust(user_id, cash=payout, **fields)
        if dropped:
            await self.db.add_item(user_id, dropped, 1)

        colors = {"Secret": SECRET, "Mythical": PURPLE, "Legendary": GOLD, "Epic": GOLD}
        color = colors.get(catch["tier"], BLUE)
        lines = [
            f"{catch['emoji']} You reeled in a **{catch['tier']} {catch['name']}**.",
            f"The dock pays {coins(payout)}.",
        ]
        if trident:
            lines.append("🔱 Poseidon's Trident doubled the haul and drew in rarer fish.")
        elif net:
            lines.append("🕸️ Your Fishing Net added +25%.")
        if dropped:
            drop = config.ITEMS[dropped]
            lines.append(f"🎁 You also fished up a {drop['emoji']} **{drop['name']}**!")
        lines.append(f"Wallet: **{new_row['cash']:,}**")
        embed = base_embed("🎣 Catch hauled in", "\n".join(lines), color)
        await send(interaction, embed)

    # ---------------------------------------------------------------- shop

    @app_commands.command(name="shop", description="Browse items that give you an edge")
    async def shop(self, interaction: discord.Interaction) -> None:
        embed = base_embed(
            "🛒 Black Market",
            "Buy with `/buy <item> <qty>` - flip things back with `/sell` (at a cut).\n"
            "Mythical and Secret gear never goes on sale - reel some in at `/fish` or watch `/auction`.",
            GOLD,
        )
        for item in config.ITEMS.values():
            if config.rarity(item):
                continue
            kind = "usable with `/use`" if item["usable"] else "auto-equips"
            embed.add_field(
                name=f"{item['emoji']} {item['name']} - {coins(item['price'])}",
                value=f"{item['description']}\n*{kind}*",
                inline=False,
            )
        await send(interaction, embed)

    @app_commands.command(name="buy", description="Buy an item from the shop")
    @app_commands.describe(item="What to buy", qty="How many")
    @app_commands.choices(
        item=[
            app_commands.Choice(name=f"{i['emoji']} {i['name']}", value=key)
            for key, i in config.ITEMS.items()
            if not config.rarity(i)
        ]
    )
    async def buy(self, interaction: discord.Interaction, item: app_commands.Choice[str], qty: app_commands.Range[int, 1, 10] = 1) -> None:
        item_id = item.value
        meta = config.ITEMS[item_id]
        tier = config.rarity(meta)
        if tier:
            await deny(
                interaction,
                f"{tier} items never go on sale - reel them in at `/fish`, win them at `/auction` or ask the owner.",
            )
            return
        total = meta["price"] * qty

        row = await self._row(interaction.user.id)
        if row["cash"] < total:
            await deny(interaction, f"That costs {coins(total)} - you only have {coins(row['cash'])}.")
            return

        await self.db.adjust(interaction.user.id, cash=-total)
        await self.db.add_item(interaction.user.id, item_id, qty)
        await send(
            interaction,
            success_embed(
                "Purchase complete",
                f"Bought **{qty}x {meta['emoji']} {meta['name']}** for {coins(total)}.\n"
                f"{meta['description']}",
            ),
        )

    @app_commands.command(name="sell", description="Sell items from your inventory for buebs")
    @app_commands.describe(item="What to sell", qty="How many")
    @app_commands.choices(
        item=[app_commands.Choice(name=f"{i['emoji']} {i['name']}", value=key) for key, i in config.ITEMS.items()]
    )
    async def sell(self, interaction: discord.Interaction, item: app_commands.Choice[str], qty: app_commands.Range[int, 1, 10] = 1) -> None:
        item_id = item.value
        meta = config.ITEMS[item_id]
        owned = await self.db.get_item_qty(interaction.user.id, item_id)
        if owned < qty:
            if owned:
                await deny(interaction, f"You only have **{owned}**x {meta['emoji']} {meta['name']}.")
            else:
                await deny(interaction, f"You don't own a {meta['emoji']} {meta['name']} - see `/inventory`.")
            return

        each = mechanics.sell_price(item_id)
        total = each * qty
        await self.db.remove_item(interaction.user.id, item_id, qty)
        new_row = await self.db.adjust(interaction.user.id, cash=total)

        tier = config.rarity(meta)
        if tier:
            terms = f"{coins(each)} each - {tier.lower()} gear holds its full value"
        else:
            terms = (
                f"{coins(each)} each - the fence pays {int(mechanics.SELL_RATE * 100)}% "
                f"of the {coins(meta['price'])} shop price"
            )
        await send(
            interaction,
            success_embed(
                "Sold",
                f"Sold **{qty}x {meta['emoji']} {meta['name']}** for {coins(total)}.\n"
                f"{terms}.\n"
                f"Wallet: **{new_row['cash']:,}**",
            ),
        )

    @app_commands.command(name="inventory", description="Show what you are carrying")
    @app_commands.describe(user="Whose inventory to inspect (defaults to you)")
    async def inventory(self, interaction: discord.Interaction, user: discord.User | None = None) -> None:
        target = user or interaction.user
        owned = await self.db.get_inventory(target.id)
        if not owned:
            await send(interaction, base_embed(f"{target.display_name}'s inventory", "Empty pockets..."))
            return

        total_value = 0
        sell_value = 0
        lines = []
        for item_id, qty in owned.items():
            meta = config.ITEMS.get(item_id)
            if meta is None:
                continue
            value = meta["price"] * qty
            total_value += value
            sell_value += mechanics.sell_price(item_id) * qty
            lines.append(f"{meta['emoji']} **{meta['name']}** x{qty} - {coins(value)}")
        embed = base_embed(f"{target.display_name}'s inventory", "\n".join(lines), BLUE)
        embed.set_footer(text=f"Total value: {coins(total_value)} | `/sell` pays {coins(sell_value)}")
        await send(interaction, embed)

    @app_commands.command(name="iteminfo", description="Show what an item does and how to use it")
    @app_commands.describe(item="Which item to look up")
    @app_commands.choices(
        item=[app_commands.Choice(name=f"{i['emoji']} {i['name']}", value=key) for key, i in config.ITEMS.items()]
    )
    async def item_info(self, interaction: discord.Interaction, item: app_commands.Choice[str]) -> None:
        item_id = item.value
        meta = config.ITEMS[item_id]
        owned = await self.db.get_item_qty(interaction.user.id, item_id)

        tier = config.rarity(meta)
        if tier is not None:
            kind = tier
            source = "Never sold at `/shop` - reel one in at `/fish`, win it at `/auction` or ask the bot owner for it."
        else:
            kind = "Consumable" if meta["usable"] else "Auto-equips"
            source = f"Sold at `/shop` - `/buy {item_id} <qty>` costs {coins(meta['price'])} each."
        usage = (
            f"`/use {item_id}` - one is spent every time you use it."
            if meta["usable"]
            else "No command - it works automatically as long as you own one."
        )

        embed = base_embed(
            f"{meta['emoji']} {meta['name']}",
            meta["description"],
            SECRET if tier == "Secret" else PURPLE if tier else GOLD,
        )
        embed.add_field(name="Type", value=kind, inline=True)
        embed.add_field(name="Value", value=f"{coins(meta['price'])}\nSell: {coins(mechanics.sell_price(item_id))}", inline=True)
        embed.add_field(name="You own", value=f"**{owned}**", inline=True)
        weapon_field = await self._weapon_field(interaction.user.id, item_id, owned)
        if weapon_field is not None:
            embed.add_field(name=weapon_field[0], value=weapon_field[1], inline=False)
        embed.add_field(name="How to use it", value=usage, inline=False)
        embed.add_field(name="How to get it", value=source, inline=False)
        await send(interaction, embed)

    async def _weapon_field(self, user_id: int, item_id: str, owned: int) -> tuple[str, str] | None:
        """Extra stat block for the two weapons, or None for everything else."""
        if item_id == mechanics.GLOCK_18_ID:
            state = await self.db.weapon_state(user_id, item_id)
            next_shot = state["uses"] + 1
            value = (
                f"+{round(mechanics.GLOCK_18_BONUS * 100)}% on /crime, /rob and /heist. "
                f"Break chance: {mechanics.break_ramp_text()}."
            )
            if owned:
                value += (
                    f"\nYours has fired **{state['uses']}** shot(s) - shot "
                    f"**{next_shot}** blows up {int(mechanics.glock_break_chance(next_shot) * 100)}% of the time."
                )
            return "Wear & tear", value

        if item_id == mechanics.AK47_ID:
            state = await self.db.weapon_state(user_id, item_id)
            reload_left = max(0, state["reload_until"] - mechanics.now_ts())
            value = (
                f"+{round(mechanics.AK47_BONUS * 100)}% on /crime, /rob and /heist. "
                f"Never breaks, never jams."
            )
            if reload_left:
                value += (
                    f"\nYour magazine is empty - reloading for **{humanize(reload_left)}** "
                    f"({mechanics.AK47_AMMO} rounds back when it's done)."
                )
            else:
                value += f"\nYour magazine: **{state['ammo']}/{mechanics.AK47_AMMO}** rounds ready."
            value += f" Fires all {mechanics.AK47_AMMO}, then a {mechanics.AK47_RELOAD}s reload."
            return "Ammo & reload", value

        return None

    @app_commands.command(name="use", description="Use a consumable item")
    @app_commands.describe(item="Which item to use")
    @app_commands.choices(
        item=[
            app_commands.Choice(name=f"{i['emoji']} {i['name']}", value=key)
            for key, i in config.ITEMS.items()
            if i["usable"]
        ]
    )
    async def use(self, interaction: discord.Interaction, item: app_commands.Choice[str]) -> None:
        user_id = interaction.user.id
        item_id = item.value
        meta = config.ITEMS[item_id]

        if await self.db.get_item_qty(user_id, item_id) <= 0:
            await deny(interaction, f"You don't own a {meta['emoji']} {meta['name']}. See `/shop`.")
            return

        row = await self._row(user_id)

        if item_id == "lockpick":
            if not mechanics.is_jailed(row):
                await deny(interaction, "You're not in jail - save the lockpick for a rainy day.")
                return
            await self.db.remove_item(user_id, item_id, 1)
            await self.db.update_user(
                user_id,
                jailed_until=0,
                jail_strikes=max(0, row["jail_strikes"] - 1),
            )
            await send(
                interaction,
                success_embed("Jailbreak", "The lockpick clicks. You're out - and one strike off your record."),
            )
            return

        if item_id == "lucky_charm":
            await self.db.remove_item(user_id, item_id, 1)
            charges = row["luck_charges"] + mechanics.GAMBLE_LUCK_CHARGES
            await self.db.update_user(user_id, luck_charges=charges)
            await send(
                interaction,
                success_embed(
                    "Charm activated",
                    f"🍀 Your next **{mechanics.GAMBLE_LUCK_CHARGES}** gambles get +{mechanics.GAMBLE_LUCK_BONUS}% "
                    f"win chance. Charges: **{charges}**",
                ),
            )
            return

        if item_id == "energy_drink":
            remaining = mechanics.cooldown_remaining(row, "last_work", config.WORK_COOLDOWN)
            if remaining <= 0:
                await deny(interaction, "`/work` is already ready - drink it after your next shift.")
                return
            await self.db.remove_item(user_id, item_id, 1)
            await self.db.update_user(user_id, last_work=row["last_work"] - remaining // 2)
            await send(
                interaction,
                success_embed(
                    "Buzzing",
                    f"🥤 Your `/work` cooldown dropped from **{humanize(remaining)}** to "
                    f"**{humanize(remaining - remaining // 2)}**.",
                ),
            )
            return

        if item_id == "coffee":
            remaining = mechanics.cooldown_remaining(row, "last_fish", config.FISH_COOLDOWN)
            if remaining <= 0:
                await deny(interaction, "`/fish` is already ready - drink it after your next cast.")
                return
            await self.db.remove_item(user_id, item_id, 1)
            await self.db.update_user(user_id, last_fish=row["last_fish"] - remaining // 2)
            await send(
                interaction,
                success_embed(
                    "Wide awake",
                    f"☕ Your `/fish` cooldown dropped from **{humanize(remaining)}** to "
                    f"**{humanize(remaining - remaining // 2)}**.",
                ),
            )
            return

        if item_id == "worm_bait":
            await self.db.remove_item(user_id, item_id, 1)
            charges = row["bait_charges"] + mechanics.FISH_BAIT_CHARGES
            await self.db.update_user(user_id, bait_charges=charges)
            await send(
                interaction,
                success_embed(
                    "Bait on the hook",
                    f"🪱 Your next **{mechanics.FISH_BAIT_CHARGES}** `/fish` casts are guaranteed "
                    f"bites. Charges: **{charges}**",
                ),
            )
            return

        if item_id == "moonwater_vial":
            await self.db.remove_item(user_id, item_id, 1)
            charges = row["bait_charges"] + mechanics.FISH_MOONWATER_CHARGES
            await self.db.update_user(
                user_id,
                last_daily=0,
                last_work=0,
                last_fish=0,
                last_gamble=0,
                last_crime=0,
                last_rob=0,
                last_heist=0,
                bait_charges=charges,
            )
            await send(
                interaction,
                success_embed(
                    "Moonwater splash",
                    "🌙 Every cooldown is gone - and your next "
                    f"**{mechanics.FISH_MOONWATER_CHARGES}** `/fish` casts are guaranteed bites. "
                    f"Charges: **{charges}**",
                ),
            )
            return

        if item_id == "kraken_scale":
            if row["fish_jackpot"]:
                await deny(
                    interaction,
                    "The kraken is already circling - spend that `/fish` cast before calling another.",
                )
                return
            await self.db.remove_item(user_id, item_id, 1)
            await self.db.update_user(user_id, fish_jackpot=1)
            await send(
                interaction,
                base_embed(
                    "The kraken stirs",
                    "🐙 One cast is claimed by the deep: your next `/fish` is a guaranteed "
                    f"**{coins(mechanics.FISH_KRAKEN_JACKPOT)}** jackpot.",
                    SECRET,
                ),
            )
            return

        if item_id == "phoenix_feather":
            await self.db.remove_item(user_id, item_id, 1)
            await self.db.update_user(user_id, jailed_until=0, jail_strikes=0)
            await send(
                interaction,
                success_embed(
                    "Reborn",
                    "🪶 The feather burns away to ash - you walk free and your strike record "
                    "is wiped clean.",
                ),
            )
            return

        if item_id == "star_shard":
            await self.db.remove_item(user_id, item_id, 1)
            charges = row["luck_charges"] + 3 * mechanics.GAMBLE_LUCK_CHARGES
            await self.db.update_user(user_id, luck_charges=charges)
            await send(
                interaction,
                success_embed(
                    "Starlight",
                    f"✨ Your next **{charges}** gambles get +{mechanics.GAMBLE_LUCK_BONUS}% win "
                    f"chance. Charges: **{charges}**",
                ),
            )
            return

        if item_id == "time_turner":
            await self.db.remove_item(user_id, item_id, 1)
            await self.db.update_user(
                user_id,
                last_daily=0,
                last_work=0,
                last_fish=0,
                last_gamble=0,
                last_crime=0,
                last_rob=0,
                last_heist=0,
            )
            await send(
                interaction,
                success_embed(
                    "Time rewritten",
                    "⏳ Every cooldown is gone - `/daily`, `/work`, `/fish`, `/crime`, "
                    "`/rob` and `/heist` are all ready again.",
                ),
            )
            return

        if item_id == "loaded_dice":
            if row["rigged_gamble"]:
                await deny(
                    interaction,
                    "Your next gamble is already rigged - spend that roll before loading another.",
                )
                return
            await self.db.remove_item(user_id, item_id, 1)
            await self.db.update_user(user_id, rigged_gamble=1)
            await send(
                interaction,
                base_embed(
                    "The dice are loaded",
                    "🎲 One roll is weighted in your favour: your next `/gamble` wins "
                    "no matter what the machine shows. One use, one round.",
                    SECRET,
                ),
            )
            return

        await deny(interaction, "That item can't be used directly.")

    # ---------------------------------------------------------------- bank stats

    @app_commands.command(name="leaderboard", description="The richest players everywhere")
    async def leaderboard(self, interaction: discord.Interaction) -> None:
        await defer(interaction)
        added, _ignored, _blind = await self._register_members(interaction)
        seeded = len(added)
        rows = await self.db.leaderboard(config.LEADERBOARD_SIZE)
        if not rows:
            await deny(interaction, "Nobody has any money yet. Go `/work` for it.")
            return

        guild = interaction.guild
        medals = ["🥇", "🥈", "🥉"]
        lines = []
        for index, entry in enumerate(rows, start=1):
            badge = medals[index - 1] if index <= 3 else f"**{index}.**"
            member = guild.get_member(entry["user_id"]) if guild else None
            if member is None and guild is not None:
                try:
                    member = await guild.fetch_member(entry["user_id"])
                except (discord.NotFound, discord.HTTPException, discord.Forbidden):
                    member = None
            name = member.display_name if member else f"<@{entry['user_id']}>"
            lines.append(f"{badge} {name} - {coins(entry['net'])}")

        embed = base_embed("💰 Richest players", "\n".join(lines), GOLD)
        if seeded:
            embed.set_footer(text=f"Registered {seeded} new member wallet(s) on this server")
        await send(interaction, embed)

    async def _register_members(self, interaction: discord.Interaction) -> tuple[list[int], int, bool]:
        """Give every member of the invoking server a wallet so they show up on the board.

        Returns the ids that were created, how many were skipped for already having
        one, and whether the member list was unreadable at all (``blind``) - which is
        what happens when this runs from a user install in a server the bot was never
        invited to: Discord refuses to hand out members to a bot that isn't there.
        """
        guild = interaction.guild
        if interaction.guild_id is None:
            return [], 0, False
        try:
            ids = await self.bot.member_ids(interaction.guild_id)
        except (discord.HTTPException, OSError):
            ids = [member.id for member in (guild.members if guild else []) if not getattr(member, "bot", False)]
            if not ids:
                return [], 0, True
        added = await self.db.seed_users(ids)
        others = [user_id for user_id in ids if user_id != interaction.user.id]
        return added, len(others) - len(added), False

    def _invite_link(self) -> str | None:
        if self.bot.user is None:
            return None
        return (
            "https://discord.com/oauth2/authorize"
            f"?client_id={self.bot.user.id}&integration_type=0&scopes=bot%20applications.commands"
        )

    # ---------------------------------------------------------------- register

    def _bot_permissions_value(self, interaction: discord.Interaction) -> str:
        if interaction.guild_id is None:
            return "Not in a server - there are no channel permissions to check."
        perms = interaction.app_permissions
        if perms.administrator:
            return "✅ **Administrator** - every permission is granted here."
        granted = ", ".join(name.replace("_", " ") for name, value in perms if value) or "none"
        value = f"✅ Granted: {granted}"
        missing = [
            f"**{name.replace('_', ' ')}** - {why}"
            for name, why in FEATURE_PERMISSIONS
            if not getattr(perms, name)
        ]
        if missing:
            value += "\n⚠️ Missing: " + ", ".join(missing)
        return value if len(value) <= 1024 else value[:1021] + "..."

    async def _admin_commands_value(self, interaction: discord.Interaction) -> str:
        menus = {
            command.name
            for command in self.bot.tree.get_commands()
            if isinstance(command, app_commands.ContextMenu)
        }
        slash = [name for name in config.OWNER_COMMANDS if name not in menus]
        right_click = [name for name in config.OWNER_COMMANDS if name in menus]
        lines = [", ".join(f"`/{name}`" for name in slash)]
        if right_click:
            lines.append("Right-click → **Apps**: " + ", ".join(f"`{name}`" for name in right_click))
        owner = interaction.user.id in config.OWNER_IDS or await interaction.client.is_owner(
            interaction.user
        )
        if not owner:
            return "🔒 None for you - all of them are owner-only:\n" + "\n".join(lines)
        value = f"✅ You can use all **{len(config.OWNER_COMMANDS)}**:\n" + "\n".join(lines)
        member_perms = getattr(interaction.user, "guild_permissions", None)
        if interaction.guild is not None and member_perms is not None and not member_perms.administrator:
            value += "\n⚠️ You need **Administrator** in this server before Discord shows them."
        return value

    @app_commands.command(
        name="register",
        description="Owner only: add you (and everyone here) to the money database - only you see the reply",
    )
    @app_commands.default_permissions(administrator=True)
    async def register(self, interaction: discord.Interaction) -> None:
        allowed = await allows_owner(interaction)
        if not allowed:
            message = "🔒 This is an owner only command."
            log.info("REGISTER by <@%s>: allowed=False message=%s", interaction.user.id, message)
            await deny(interaction, message)
            return

        await defer(interaction, ephemeral=True)
        await self._row(interaction.user.id)
        added, ignored, blind = await self._register_members(interaction)
        row = await self._row(interaction.user.id)

        lines = ["Added you to the money database."]
        if blind:
            log.info(
                "REGISTER by <@%s> in guild %s: allowed=True bot is not in this server, "
                "member list unreadable - only the caller was added",
                interaction.user.id,
                interaction.guild_id,
            )
            invite = self._invite_link()
            lines.append(
                "⚠️ The bot isn't in this server, so it can't see anyone else here."
                + (f" Invite it (<{invite}>) and run `/register` again to add everyone." if invite else "")
            )
        else:
            log.info(
                "REGISTER by <@%s>: allowed=True added %d wallet(s) %s | ignored %d already registered",
                interaction.user.id,
                len(added),
                ", ".join(str(user_id) for user_id in added) or "-",
                ignored,
            )
            others = len(added) + ignored
            if added:
                lines.append(f"Also registered **{len(added)}** other member wallet(s) in this server.")
            elif others:
                lines.append(
                    f"All **{others}** other member(s) here already had a wallet - everyone here is covered."
                )
        lines.append(f"Wallet: **{coins(row['cash'])}** | Bank: **{coins(row['bank'])}**")
        lines.append("Nobody else was told - this reply is just for you.")
        embed = success_embed("Registered", "\n".join(lines))
        embed.add_field(
            name="🤖 Bot permissions here",
            value=self._bot_permissions_value(interaction),
            inline=False,
        )
        embed.add_field(
            name="🛠️ Admin commands you can use",
            value=await self._admin_commands_value(interaction),
            inline=False,
        )
        await send(interaction, embed, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Economy(bot))
