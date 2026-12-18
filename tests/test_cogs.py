"""Integration tests: drive the real cogs with fake Discord interactions."""

import asyncio
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import suppress
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import discord
from discord import app_commands
from discord.utils import MISSING

import bot as botmod
import cogs.owner as owner_mod
import config
import mechanics
import utils
from database import Database
from utils import GREEN, RED, coins


class FakeAvatar:
    url = "https://example.com/avatar.png"


class FakeUser:
    def __init__(self, user_id: int, name: str, bot_flag: bool = False) -> None:
        self.id = user_id
        self.name = name
        self.bot = bot_flag
        self.display_name = name
        self.display_avatar = FakeAvatar()
        self.dms: list[dict] = []
        self.fail_dm = False
        self.guild_permissions = discord.Permissions.none()

    async def send(self, *, content=None, embed=None, **kwargs):
        if self.fail_dm:
            raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Cannot send messages")
        self.dms.append({"content": content, "embed": embed, "view": kwargs.get("view")})
        return FakeMessage(self.dms)

    @property
    def mention(self) -> str:
        return f"<@{self.id}>"

    def __str__(self) -> str:
        return self.mention


class FakeGuild:
    def __init__(self, guild_id: int) -> None:
        self.id = guild_id
        self.members: list[FakeUser] = []
        self.roles: list[FakeRole] = []
        self.channels: list[FakeChannel] = []
        self.created_roles: list[FakeRole] = []
        self.fail_create = False
        self.fail_edit_next = False
        self.me = SimpleNamespace(
            top_role=FakeRole(998, "bot role", position=50),
            guild_permissions=discord.Permissions(administrator=True),
        )

    def get_member(self, user_id: int):
        return next((member for member in self.members if member.id == user_id), None)

    def get_role(self, role_id: int):
        return next((role for role in self.roles if role.id == role_id), None)

    def get_channel(self, channel_id: int):
        return next((channel for channel in self.channels if channel.id == channel_id), None)

    def put_member(self, member) -> None:
        """Swap a member object in under its id, the way the cache would hold it."""
        self.members = [other for other in self.members if other.id != member.id]
        self.members.append(member)

    async def fetch_channel(self, channel_id: int):
        channel = self.get_channel(channel_id)
        if channel is not None:
            return channel
        raise discord.NotFound(SimpleNamespace(status=404, reason="Unknown Channel"), "channel not found")

    async def fetch_member(self, user_id: int):
        member = next((member for member in self.members if member.id == user_id), None)
        if member is not None:
            return member
        raise discord.NotFound(SimpleNamespace(status=404, reason="Unknown Member"), "member not found")

    async def create_role(self, *, name, permissions=None, reason=None, **kwargs):
        if self.fail_create:
            raise discord.HTTPException(SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions")
        self.create_reason = reason
        role = FakeRole(900 + len(self.created_roles), name)
        role.position = len(self.roles)
        role.fail_edit = self.fail_edit_next
        role.permissions = permissions or discord.Permissions.none()
        self.created_roles.append(role)
        self.roles.append(role)
        return role

    async def edit_role_positions(self, positions, *, reason=None):
        self.position_reason = reason
        updated = []
        for role, position in positions.items():
            if role.fail_edit:
                raise discord.HTTPException(SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions")
            role.position = position
            updated.append(role)
        return updated


class FakeClient:
    def __init__(self, owner_id: int | None = None, bot=None) -> None:
        self.owner_id = owner_id
        self.bot = bot

    async def is_owner(self, user: FakeUser) -> bool:
        return self.owner_id is not None and user.id == self.owner_id

    def get_cog(self, name: str):
        return self.bot.get_cog(name) if self.bot is not None else None


class FakeMessage:
    def __init__(self, sink: list) -> None:
        self.sink = sink

    async def edit(self, *, content=None, embed=None, view=None, **kwargs):
        self.sink.append({"kind": "message.edit", "content": content, "embed": embed, "view": view})


class FakePostedMessage:
    """A message FakeChannel handed out - it has an id and can be edited or deleted."""

    def __init__(self, channel: "FakeChannel", message_id: int, record: dict) -> None:
        self.channel = channel
        self.id = message_id
        self.record = record

    async def edit(self, *, content=None, embed=None, view=None, **kwargs):
        self.channel.history.append(content)
        self.record["content"] = content
        self.record["embed"] = embed

    async def delete(self, **kwargs):
        self.channel.messages.pop(self.id, None)


class FakeChannel:
    type = discord.ChannelType.text
    position = 0
    category_id = None

    def __init__(self, channel_id: int = 1, name: str = "general") -> None:
        self.id = channel_id
        self.name = name
        self.sent: list[dict] = []
        self.history: list = []
        self.next_message_id = 9000
        self.messages: dict[int, FakePostedMessage] = {}
        self.overwrites: dict[int, discord.PermissionOverwrite] = {}
        self.permission_calls: list[dict] = []
        self.fail_permissions = False

    @property
    def mention(self) -> str:
        return f"<#{self.id}>"

    def overwrites_for(self, target):
        stored = self.overwrites.get(target.id)
        if stored is None:
            return discord.PermissionOverwrite()
        return discord.PermissionOverwrite.from_pair(*stored.pair())

    async def set_permissions(self, target, *, overwrite=None, reason=None, **permissions):
        if self.fail_permissions:
            raise discord.HTTPException(SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions")
        self.permission_calls.append({"target": target, "overwrite": overwrite, "reason": reason})
        if overwrite is None:
            self.overwrites.pop(target.id, None)
        else:
            self.overwrites[target.id] = overwrite

    async def send(self, content=None, *, embed=None, reference=None, **kwargs):
        record = {
            "content": content,
            "embed": embed,
            "reference": reference,
            "file": kwargs.get("file"),
            "view": kwargs.get("view"),
        }
        self.sent.append(record)
        self.history.append(content)
        message = FakePostedMessage(self, self.next_message_id, record)
        self.next_message_id += 1
        self.messages[message.id] = message
        return message

    async def fetch_message(self, message_id: int) -> FakePostedMessage:
        try:
            return self.messages[message_id]
        except KeyError:
            raise discord.NotFound(
                SimpleNamespace(status=404, reason="Unknown Message"), "message not found"
            ) from None


class FakeResponse:
    def __init__(self, sink: list, channel: "FakeChannel | None" = None) -> None:
        self.sink = sink
        self.channel = channel
        self.original: FakePostedMessage | None = None
        self.fail_once: Exception | None = None
        self._done = False

    def is_done(self) -> bool:
        return self._done

    async def send_message(self, content=None, *, embed=None, view=MISSING, ephemeral=False, **kwargs):
        if self.fail_once is not None:
            failure, self.fail_once = self.fail_once, None
            raise failure
        stored = None if view is MISSING else view
        if view is not MISSING and not view.is_finished():  # mirrors InteractionResponse.send_message
            stored = view
        self._done = True
        self.sink.append(
            {"kind": "response", "content": content, "embed": embed, "view": stored, "ephemeral": ephemeral}
        )
        if ephemeral or self.channel is None:
            return
        self.original = await self.channel.send(content, embed=embed, view=stored)

    async def edit_message(self, *, content=None, embed=None, view=None, **kwargs):
        self._done = True
        self.sink.append({"kind": "response.edit", "content": content, "embed": embed, "view": view})

    async def defer(self, *, ephemeral: bool = False, **kwargs):
        self._done = True
        self.sink.append({"kind": "defer", "ephemeral": ephemeral})


class FakeFollowup:
    def __init__(self, sink: list) -> None:
        self.sink = sink

    async def send(self, content=None, *, embed=None, view=None, ephemeral=False, wait=True, **kwargs):
        self.sink.append(
            {"kind": "followup", "content": content, "embed": embed, "view": view, "ephemeral": ephemeral}
        )
        return FakeMessage(self.sink)


class FakeInteraction:
    def __init__(
        self, guild: FakeGuild | None, user: FakeUser, client=None, channel: FakeChannel | None = None
    ) -> None:
        self.guild = guild
        self.guild_id = guild.id if guild is not None else None
        self.channel = channel if channel is not None else FakeChannel()
        self.channel_id = self.channel.id
        self.user = user
        self.client = client if client is not None else FakeClient()
        self.app_permissions = discord.Permissions(manage_roles=True)
        self.sent: list[dict] = []
        self.response = FakeResponse(self.sent, channel=self.channel)
        self.followup = FakeFollowup(self.sent)
        self.command = None
        self._original = FakeMessage(self.sent)

    async def edit_original_response(self, *, content=None, embed=None, view=None, **kwargs):
        self.sent.append({"kind": "original.edit", "content": content, "embed": embed, "view": view})

    async def original_response(self):
        if self.response.original is not None:
            return self.response.original
        return self._original

    def use_channel(self, channel: FakeChannel) -> None:
        """A command that answers by posting in the channel the bot itself writes to."""
        self.channel = channel
        self.channel_id = channel.id
        self.response.channel = channel

    # test helpers -----------------------------------------------------
    @property
    def last(self) -> dict:
        return self.sent[-1]

    @property
    def last_embed(self) -> discord.Embed:
        return self.sent[-1]["embed"]

    @property
    def denied(self) -> bool:
        embed = self.sent[-1]["embed"]
        return bool(self.sent[-1].get("ephemeral")) and embed is not None and embed.title == "Nope"


def choice(value: str) -> app_commands.Choice:
    return app_commands.Choice(name=value, value=value)


class FakeMember(FakeUser):
    """Members are passed straight through by the cogs; identity is all that matters."""

    def __init__(self, user: FakeUser) -> None:
        super().__init__(user.id, user.name, user.bot)
        self.dms = user.dms  # share the inbox with the original user
        self.roles_added: list = []
        self.roles_removed: list = []
        self.fail_add = False
        self.fail_timeout = False
        self.timeout_until = None
        self.timeout_reason = None

    async def add_roles(self, *roles, reason=None):
        if self.fail_add:
            raise discord.HTTPException(SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions")
        self.roles_added.extend(roles)
        self.add_reason = reason

    async def remove_roles(self, *roles, reason=None):
        if self.fail_add:
            raise discord.HTTPException(SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions")
        self.roles_removed.extend(roles)
        self.remove_reason = reason

    async def timeout(self, until, *, reason=None):
        if self.fail_timeout:
            raise discord.Forbidden(
                SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions"
            )
        self.timeout_until = until
        self.timeout_reason = reason


class FakeRole:
    def __init__(self, role_id: int, name: str, position: int = 1, *, managed: bool = False) -> None:
        self.id = role_id
        self.name = name
        self.position = position
        self.managed = managed
        self.permissions = discord.Permissions.none()
        self.mentionable = False
        self.hoist = False
        self.deleted = False
        self.fail_edit = False
        self.fail_delete = False

    @property
    def mention(self) -> str:
        return f"<@&{self.id}>"

    def is_default(self) -> bool:
        return self.id == 0

    def __str__(self) -> str:
        return self.name

    async def edit(self, **kwargs):
        if self.fail_edit:
            raise discord.HTTPException(SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions")
        self.edit_reason = kwargs.get("reason")
        if "position" in kwargs:
            self.position = kwargs["position"]
        if "permissions" in kwargs:
            self.permissions = discord.Permissions(kwargs["permissions"].value)
        if "mentionable" in kwargs:
            self.mentionable = kwargs["mentionable"]
        if "hoist" in kwargs:
            self.hoist = kwargs["hoist"]
        return self

    async def delete(self, *, reason=None):
        if self.fail_delete:
            raise discord.HTTPException(SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions")
        self.delete_reason = reason
        self.deleted = True


class PayloadMember(discord.Member):
    """What discord.py builds from interaction resolved data when the member cache is cold."""

    def __init__(self, user: FakeUser) -> None:
        self._user = user
        self.roles_added: list = []
        self.roles_removed: list = []

    def __str__(self) -> str:
        return self.mention

    async def add_roles(self, *roles, reason=None):
        self.roles_added.extend(roles)

    async def remove_roles(self, *roles, reason=None):
        self.roles_removed.extend(roles)


class FakeAttachment:
    def __init__(self, filename: str = "cat.png") -> None:
        self.filename = filename

    async def to_file(self):
        return f"FILE:{self.filename}"


class FakeRightClickMessage:
    """Stands in for the Message a message-context-menu command hands over."""

    def __init__(self, channel, message_id: int = 77, jump_url: str = "https://discord.com/channels/100/1/77") -> None:
        self.channel = channel
        self.id = message_id
        self.jump_url = jump_url
        self._state = None
        self.guild = None
        self.deleted = False
        self.fail_delete: Exception | None = None
        self.gone = False

    def to_message_reference(self):
        return {"message_id": self.id, "channel_id": self.channel.id}

    async def delete(self, **kwargs):
        if self.gone:
            raise discord.NotFound(
                SimpleNamespace(status=404, reason="Unknown Message"), "Unknown Message"
            )
        if self.fail_delete is not None:
            raise self.fail_delete
        self.deleted = True


class FakeCommandHttp:
    """Stands in for the bot-token REST reads the owner-command lock makes."""

    def __init__(self, commands=None, guild_commands=None, command_permissions=None) -> None:
        self.global_commands = commands or []
        self.guild_commands = guild_commands or []
        self.command_permissions = command_permissions or {}
        self.fail_with: Exception | None = None
        self.reads: list[tuple[int, str]] = []

    async def get_global_commands(self, application_id):
        if self.fail_with is not None:
            raise self.fail_with
        return list(self.global_commands)

    async def get_guild_commands(self, application_id, guild_id):
        if self.fail_with is not None:
            raise self.fail_with
        return list(self.guild_commands)

    async def get_application_command_permissions(self, application_id, guild_id, command_id):
        self.reads.append((guild_id, str(command_id)))
        stored = self.command_permissions.get((guild_id, str(command_id)))
        if stored is None:
            raise discord.HTTPException(
                SimpleNamespace(status=404, reason="Unknown Message"),
                "404 Unknown application command permissions",
            )
        return {"permissions": stored}

    async def close(self):
        return None


class FakeBearerResponse:
    def __init__(self, status: int, payload: dict | None = None, text: str = "") -> None:
        self.status = status
        self._payload = payload or {}
        self._text = text

    async def json(self):
        return self._payload

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeBearerSession:
    """Stands in for the Bearer-token session - Discord refuses bot tokens here."""

    def __init__(self, token_status: int = 200, token: dict | None = None, put_status: int = 200) -> None:
        self.token_status = token_status
        self.put_status = put_status
        self.token = token if token is not None else {
            "access_token": "bearer-token",
            "token_type": "Bearer",
            "expires_in": 604800,
            "scope": "applications.commands.permissions.update",
        }
        self.posts: list[dict] = []
        self.puts: list[dict] = []
        self.fail_put_with: Exception | dict[int, Exception] | None = None
        self.rate_limited_puts = 0
        self.closed = False

    def post(self, url, **kwargs):
        self.posts.append({"url": url, **kwargs})
        return FakeBearerResponse(self.token_status, self.token, "invalid client")

    def put(self, url, **kwargs):
        guild_id = int(url.split("/guilds/")[1].split("/")[0])
        if isinstance(self.fail_put_with, dict):
            failure = self.fail_put_with.get(guild_id)
        else:
            failure = self.fail_put_with
        if failure is not None:
            raise failure
        if self.rate_limited_puts:
            self.rate_limited_puts -= 1
            return FakeBearerResponse(
                429, {"message": "You are being rate limited.", "retry_after": 0.01}, "rate limited"
            )
        self.puts.append({"url": url, **kwargs})
        return FakeBearerResponse(self.put_status, {}, "Bots cannot use this endpoint")

    async def close(self):
        self.closed = True

    @property
    def edits(self) -> list[dict]:
        """Every PUT, split back into the guild/command/payload shape the tests assert on."""
        out = []
        for put in self.puts:
            parts = put["url"].split("/")
            out.append({
                "guild": int(parts[parts.index("guilds") + 1]),
                "command": parts[parts.index("commands") + 1],
                "payload": put["json"],
            })
        return out


class CogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.bot = botmod.EconomyBot()
        self.bot.db = Database(str(Path(self._tmp.name) / "cogs.db"))
        await self.bot.db.connect()
        self.bot.backups = botmod.BackupRepo(
            self.bot.db.path, str(Path(self._tmp.name) / "backups")
        )
        for cog in botmod.COGS:
            await self.bot.load_extension(cog)

        self.guild = FakeGuild(100)
        self.alice = FakeUser(1, "Alice")
        self.bob = FakeUser(2, "Bob")
        self.guild.members = [self.alice, self.bob]

        self.economy = self.bot.get_cog("Economy")
        self.gambling = self.bot.get_cog("Gambling")
        self.crime = self.bot.get_cog("Crime")
        self.owner_cog = self.bot.get_cog("Owner")
        self.auction_cog = self.bot.get_cog("Auction")
        self.giveaway_cog = self.bot.get_cog("Giveaway")
        assert self.economy and self.gambling and self.crime and self.owner_cog
        assert self.auction_cog and self.giveaway_cog

        self.channel = FakeChannel()
        self.bot.get_channel = lambda channel_id: self.channel

        self.fake_client = FakeClient(owner_id=self.alice.id, bot=self.bot)

        async def member_ids(guild_id):
            return [member.id for member in self.guild.members]

        self.bot.member_ids = member_ids

    async def asyncTearDown(self):
        if hasattr(self, "_orig_secret"):
            config.DISCORD_CLIENT_SECRET = self._orig_secret
            del self._orig_secret
        await self.bot.remove_cog("Auction")
        await self.bot.remove_cog("Giveaway")
        await self.bot.db.close()
        self._tmp.cleanup()

    def as_alice(self) -> FakeInteraction:
        return FakeInteraction(self.guild, self.alice, client=self.fake_client)

    def as_bob(self) -> FakeInteraction:
        return FakeInteraction(self.guild, self.bob, client=self.fake_client)

    def as_dm(self, guild_id: int | None = None) -> FakeInteraction:
        """A DM interaction, optionally with a guild id but no cached guild (user install)."""
        ix = FakeInteraction(None, self.alice, client=self.fake_client)
        ix.guild_id = guild_id
        return ix

    async def call(self, cog, name: str, interaction: FakeInteraction, **kwargs):
        command = getattr(cog, name)
        await command.callback(cog, interaction, **kwargs)
        return interaction

    async def call_make_role(
        self, interaction: FakeInteraction, role_name: str, permissions=None, position=None
    ):
        command = self.owner_cog.make_role
        await command.callback(self.owner_cog, interaction, role_name, permissions, position)
        return interaction

    async def call_auction(self, name: str, interaction: FakeInteraction, **kwargs):
        command = self.auction_cog.auction.get_command(name)
        await command.callback(self.auction_cog, interaction, **kwargs)
        return interaction

    async def call_giveaway(self, name: str, interaction: FakeInteraction, **kwargs):
        interaction.use_channel(self.channel)
        command = self.giveaway_cog.giveaway.get_command(name)
        await command.callback(self.giveaway_cog, interaction, **kwargs)
        return interaction

    def enter_ix(self, user: FakeUser, message_id: int) -> FakeInteraction:
        """A button press on a giveaway announcement."""
        ix = FakeInteraction(self.guild, user)
        ix.message = SimpleNamespace(id=message_id)
        return ix

    async def press_enter(self, ix: FakeInteraction) -> FakeInteraction:
        button = self.giveaway_cog.view.children[0]
        await button.callback(ix)
        return ix

    async def jailed(self, user: FakeUser, seconds: int = 600, strikes: int = 1) -> None:
        """Put a user behind bars (creating their wallet first, as the cogs do)."""
        await self.bot.db.get_user(user.id)
        await self.bot.db.update_user(
            user.id, jailed_until=mechanics.now_ts() + seconds, jail_strikes=strikes
        )

    # ------------------------------------------------------------------ economy

    async def test_daily_then_cooldown(self):
        ix = await self.call(self.economy, "daily", self.as_alice())
        self.assertFalse(ix.denied)
        self.assertIn("streak", ix.last_embed.description.lower())

        ix = await self.call(self.economy, "daily", self.as_alice())
        self.assertTrue(ix.denied)
        self.assertIn("next daily claim", ix.last_embed.description.lower())

    async def test_work_pays_and_starts_cooldown(self):
        before = (await self.bot.db.get_user(1))["cash"]
        ix = await self.call(self.economy, "work", self.as_alice())
        self.assertFalse(ix.denied)
        after = (await self.bot.db.get_user(1))["cash"]
        self.assertGreaterEqual(after, before)

        ix = await self.call(self.economy, "work", self.as_alice())
        self.assertTrue(ix.denied)

    async def test_deposit_withdraw_and_balance(self):
        ix = await self.call(self.economy, "deposit", self.as_alice(), amount="all")
        self.assertFalse(ix.denied)
        tax = mechanics.bank_tax(config.STARTING_CASH)
        row = await self.bot.db.get_user(1)
        self.assertEqual(row["cash"], 0)
        self.assertEqual(row["bank"], config.STARTING_CASH - tax)
        self.assertIn("Bank tax", ix.last_embed.description)

        ix = await self.call(self.economy, "withdraw", self.as_alice(), amount="100")
        self.assertFalse(ix.denied)
        row = await self.bot.db.get_user(1)
        self.assertEqual(row["cash"], 100)

        ix = await self.call(self.economy, "balance", self.as_alice())
        fields = {f.name: f.value for f in ix.last_embed.fields}
        self.assertIn("Net worth", fields)

    async def test_deposit_takes_one_percent(self):
        await self.bot.db.adjust(1, cash=2000)
        ix = await self.call(self.economy, "deposit", self.as_alice(), amount="1000")
        self.assertFalse(ix.denied, ix.last_embed.description)
        row = await self.bot.db.get_user(1)
        self.assertEqual(row["cash"], 1500)
        self.assertEqual(row["bank"], 1000 - mechanics.bank_tax(1000))
        self.assertIn(f"-{coins(mechanics.bank_tax(1000))}", ix.last_embed.description)

    async def test_splitting_a_deposit_no_longer_dodges_the_tax(self):
        ix = await self.call(self.economy, "deposit", self.as_alice(), amount="99")
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertEqual((await self.bot.db.get_user(1))["bank"], 99)

        ix = await self.call(self.economy, "deposit", self.as_alice(), amount="99")
        self.assertFalse(ix.denied, ix.last_embed.description)
        split = await self.bot.db.get_user(1)
        self.assertEqual(split["cash"], config.STARTING_CASH - 198)
        self.assertEqual(split["bank"], 197)
        self.assertIn(f"-{coins(1)}", ix.last_embed.description)

        ix = await self.call(self.economy, "deposit", self.as_bob(), amount="198")
        self.assertFalse(ix.denied, ix.last_embed.description)
        lump = await self.bot.db.get_user(2)
        self.assertEqual(lump["bank"], split["bank"])
        self.assertEqual(lump["cash"], config.STARTING_CASH - 198)

    async def test_pay_moves_coins(self):
        ix = await self.call(self.economy, "pay", self.as_alice(), user=FakeMember(self.bob), amount="100")
        self.assertFalse(ix.denied)
        self.assertEqual((await self.bot.db.get_user(1))["cash"], config.STARTING_CASH - 100)
        self.assertEqual((await self.bot.db.get_user(2))["cash"], config.STARTING_CASH + 100)

        ix = await self.call(self.economy, "pay", self.as_alice(), user=FakeMember(self.bob), amount="999999")
        self.assertTrue(ix.denied)

    async def test_shop_buy_inventory_use_cycle(self):
        ix = await self.call(self.economy, "shop", self.as_alice())
        field_names = [f.name for f in ix.last_embed.fields]
        self.assertTrue(any("Lockpick" in name for name in field_names), field_names)

        ix = await self.call(
            self.economy, "buy", self.as_alice(), item=choice("lockpick"), qty=1
        )
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertEqual(await self.bot.db.get_item_qty(1, "lockpick"), 1)
        self.assertEqual((await self.bot.db.get_user(1))["cash"], config.STARTING_CASH - 500)

        ix = await self.call(self.economy, "inventory", self.as_alice())
        self.assertIn("Lockpick", ix.last_embed.description)

        # not in jail yet -> lockpick refuses
        ix = await self.call(self.economy, "use", self.as_alice(), item=choice("lockpick"))
        self.assertTrue(ix.denied)

        await self.bot.db.update_user(1, jailed_until=mechanics.now_ts() + 300, jail_strikes=2)
        ix = await self.call(self.economy, "use", self.as_alice(), item=choice("lockpick"))
        self.assertFalse(ix.denied, ix.last_embed.description)
        row = await self.bot.db.get_user(1)
        self.assertFalse(mechanics.is_jailed(row))
        self.assertEqual(row["jail_strikes"], 1)
        self.assertEqual(await self.bot.db.get_item_qty(1, "lockpick"), 0)

    async def test_iteminfo_shows_description_and_usage(self):
        ix = await self.call(self.economy, "item_info", self.as_alice(), item=choice("lockpick"))
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertIn("Lockpick", ix.last_embed.title)
        self.assertIn("Slip out of jail", ix.last_embed.description)
        fields = {f.name: f.value for f in ix.last_embed.fields}
        self.assertEqual(fields["Type"], "Consumable")
        self.assertEqual(fields["You own"], "**0**")
        self.assertIn("`/use lockpick`", fields["How to use it"])
        self.assertIn("`/buy lockpick <qty>`", fields["How to get it"])
        self.assertIn("500", fields["Value"])

        await self.bot.db.add_item(1, "vault", 1)
        ix = await self.call(self.economy, "item_info", self.as_alice(), item=choice("vault"))
        fields = {f.name: f.value for f in ix.last_embed.fields}
        self.assertEqual(fields["Type"], "Auto-equips")
        self.assertEqual(fields["You own"], "**1**")
        self.assertIn("automatically", fields["How to use it"])

        ix = await self.call(self.economy, "item_info", self.as_alice(), item=choice("phoenix_feather"))
        fields = {f.name: f.value for f in ix.last_embed.fields}
        self.assertEqual(fields["Type"], "Mythical")
        self.assertIn("`/auction`", fields["How to get it"])
        self.assertIn("Never sold", fields["How to get it"])

    async def test_sell_pays_out_but_flipping_always_loses_money(self):
        await self.bot.db.adjust(1, cash=2000)
        start = (await self.bot.db.get_user(1))["cash"]

        ix = await self.call(self.economy, "sell", self.as_alice(), item=choice("lockpick"))
        self.assertTrue(ix.denied)

        await self.call(self.economy, "buy", self.as_alice(), item=choice("lockpick"), qty=2)
        self.assertEqual(await self.bot.db.get_item_qty(1, "lockpick"), 2)

        ix = await self.call(self.economy, "sell", self.as_alice(), item=choice("lockpick"), qty=5)
        self.assertTrue(ix.denied)
        self.assertEqual(await self.bot.db.get_item_qty(1, "lockpick"), 2)

        ix = await self.call(self.economy, "sell", self.as_alice(), item=choice("lockpick"), qty=2)
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertIn("the fence pays", ix.last_embed.description)
        row = await self.bot.db.get_user(1)
        spent = config.ITEMS["lockpick"]["price"] * 2
        earned = mechanics.sell_price("lockpick") * 2
        self.assertEqual(row["cash"], start - spent + earned)
        self.assertLess(row["cash"], start)  # buy 2, sell 2, still down
        self.assertEqual(await self.bot.db.get_item_qty(1, "lockpick"), 0)

    async def test_mythical_items_sell_for_their_full_price(self):
        await self.bot.db.add_item(1, "phoenix_feather", 1)
        start = (await self.bot.db.get_user(1))["cash"]

        ix = await self.call(self.economy, "sell", self.as_alice(), item=choice("phoenix_feather"))
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertIn("holds its full value", ix.last_embed.description)

        row = await self.bot.db.get_user(1)
        self.assertEqual(row["cash"], start + config.ITEMS["phoenix_feather"]["price"])
        self.assertEqual(await self.bot.db.get_item_qty(1, "phoenix_feather"), 0)

    async def test_leaderboard(self):
        await self.bot.db.adjust(2, cash=5000)
        ix = await self.call(self.economy, "leaderboard", self.as_alice())
        self.assertFalse(ix.denied)
        self.assertIn("Bob", ix.last_embed.description)

    # ------------------------------------------------------------------ gamble

    async def test_gamble_loses_or_wins_and_can_run_back_to_back(self):
        ix = await self.call(self.gambling, "gamble", self.as_alice(), amount="50")
        self.assertFalse(ix.denied, ix.last_embed and ix.last_embed.description)
        row = await self.bot.db.get_user(1)
        self.assertIn(row["cash"], (450, 550, 700))  # lose, win, jackpot

        cash = row["cash"]
        ix = await self.call(self.gambling, "gamble", self.as_alice(), amount="50")
        self.assertFalse(ix.denied, "bets are not on cooldown")
        self.assertIn((await self.bot.db.get_user(1))["cash"], (cash - 50, cash + 50, cash + 200))

    async def test_gamble_lucky_charm_is_consumed(self):
        await self.bot.db.add_item(1, "lucky_charm", 1)
        ix = await self.call(self.economy, "use", self.as_alice(), item=choice("lucky_charm"))
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertEqual((await self.bot.db.get_user(1))["luck_charges"], mechanics.GAMBLE_LUCK_CHARGES)

        ix = await self.call(self.gambling, "gamble", self.as_alice(), amount="10")
        self.assertFalse(ix.denied, ix.last_embed and ix.last_embed.description)
        row = await self.bot.db.get_user(1)
        self.assertEqual(row["luck_charges"], mechanics.GAMBLE_LUCK_CHARGES - 1)

    # ------------------------------------------------------------------ crime

    async def test_crime_success_or_jail(self):
        ix = await self.call(self.crime, "crime", self.as_alice(), crime=choice("pickpocket"))
        self.assertFalse(ix.denied, ix.last_embed.description)
        row = await self.bot.db.get_user(1)
        jailed = mechanics.is_jailed(row)
        if not jailed:
            self.assertGreaterEqual(row["cash"], config.STARTING_CASH)
        else:
            self.assertGreater(row["jail_strikes"], 0)

        # cooldown regardless of outcome
        ix = await self.call(self.crime, "crime", self.as_alice(), crime=choice("pickpocket"))
        self.assertTrue(ix.denied)

    async def test_rob_requires_a_target_with_cash(self):
        await self.bot.db.adjust(2, cash=-config.STARTING_CASH)
        ix = await self.call(self.crime, "rob", self.as_alice(), user=FakeMember(self.bob))
        self.assertTrue(ix.denied)

        await self.bot.db.adjust(2, cash=2000)
        ix = await self.call(self.crime, "rob", self.as_alice(), user=FakeMember(self.bob))
        self.assertFalse(ix.denied, ix.last_embed.description)
        bob_cash = (await self.bot.db.get_user(2))["cash"]
        alice = await self.bot.db.get_user(1)
        if ix.last_embed.title and "getaway" in ix.last_embed.title:
            self.assertLess(bob_cash, config.STARTING_CASH + 2000)
            self.assertGreater(alice["cash"], config.STARTING_CASH)
        else:
            self.assertTrue(mechanics.is_jailed(alice))

        ix = await self.call(self.crime, "rob", self.as_alice(), user=FakeMember(self.bob))
        self.assertTrue(ix.denied)

    async def test_rob_blocked_by_body_armor(self):
        await self.bot.db.adjust(2, cash=2000)
        await self.bot.db.add_item(2, "body_armor", 1)
        cash_before = (await self.bot.db.get_user(2))["cash"]

        ix = await self.call(self.crime, "rob", self.as_alice(), user=FakeMember(self.bob))
        self.assertIn("armor", ix.last_embed.description.lower())
        self.assertEqual(await self.bot.db.get_item_qty(2, "body_armor"), 0)
        self.assertEqual((await self.bot.db.get_user(2))["cash"], cash_before)
        self.assertFalse(mechanics.is_jailed(await self.bot.db.get_user(1)))
        self.assertEqual(len(self.bob.dms), 1)
        self.assertIn("armor", self.bob.dms[0]["embed"].description.lower())

    async def test_heist_runs_and_applies_cooldown(self):
        original_delay = mechanics.HEISTS["store"]["delay"]
        mechanics.HEISTS["store"]["delay"] = 0
        try:
            ix = await self.call(self.crime, "heist", self.as_alice(), target=choice("store"))
            self.assertFalse(ix.denied, ix.last_embed.description)
            self.assertGreater((await self.bot.db.get_user(1))["last_heist"], 0)

            ix = await self.call(self.crime, "heist", self.as_alice(), target=choice("store"))
            self.assertTrue(ix.denied)
        finally:
            mechanics.HEISTS["store"]["delay"] = original_delay

    # ------------------------------------------------------------------ weapons

    async def test_glock_boosts_crime_and_counts_the_shot(self):
        await self.bot.db.add_item(1, "glock_18", 1)
        chance = mechanics.CRIMES["pickpocket"]["chance"]
        mechanics.CRIMES["pickpocket"]["chance"] = 1.0
        try:
            ix = await self.call(self.crime, "crime", self.as_alice(), crime=choice("pickpocket"))
            self.assertFalse(ix.denied, ix.last_embed.description)
            self.assertIn("Glock 18", ix.last_embed.description)
            self.assertIn("+10%", ix.last_embed.description)
            self.assertEqual((await self.bot.db.weapon_state(1, "glock_18"))["uses"], 1)
            self.assertEqual(await self.bot.db.get_item_qty(1, "glock_18"), 1)
        finally:
            mechanics.CRIMES["pickpocket"]["chance"] = chance

    async def test_glock_blows_up_on_the_sixth_shot(self):
        await self.bot.db.add_item(1, "glock_18", 1)
        await self.bot.db._execute(
            "INSERT INTO weapon_state (user_id, item_id, uses, ammo, reload_until) VALUES (1, 'glock_18', 5, 0, 0)"
        )
        chance = mechanics.CRIMES["pickpocket"]["chance"]
        mechanics.CRIMES["pickpocket"]["chance"] = 1.0
        try:
            ix = await self.call(self.crime, "crime", self.as_alice(), crime=choice("pickpocket"))
            self.assertIn("blew up", ix.last_embed.description)
            self.assertEqual(await self.bot.db.get_item_qty(1, "glock_18"), 0)
            self.assertEqual((await self.bot.db.weapon_state(1, "glock_18"))["uses"], 0)
        finally:
            mechanics.CRIMES["pickpocket"]["chance"] = chance

    async def test_ak47_spends_a_round_without_breaking(self):
        await self.bot.db.add_item(1, "ak47", 1)
        chance = mechanics.CRIMES["pickpocket"]["chance"]
        mechanics.CRIMES["pickpocket"]["chance"] = 1.0
        try:
            ix = await self.call(self.crime, "crime", self.as_alice(), crime=choice("pickpocket"))
            self.assertFalse(ix.denied, ix.last_embed.description)
            self.assertIn("+20%", ix.last_embed.description)
            self.assertNotIn("blew up", ix.last_embed.description.lower())
            state = await self.bot.db.weapon_state(1, "ak47")
            self.assertEqual(state["ammo"], mechanics.AK47_AMMO - 1)
            self.assertEqual(state["reload_until"], 0)
            self.assertEqual(await self.bot.db.get_item_qty(1, "ak47"), 1)
        finally:
            mechanics.CRIMES["pickpocket"]["chance"] = chance

    async def test_rob_fires_the_glock_unless_armor_stops_it_first(self):
        await self.bot.db.add_item(1, "glock_18", 1)
        await self.bot.db.adjust(2, cash=2000)
        await self.bot.db.add_item(2, "body_armor", 1)

        ix = await self.call(self.crime, "rob", self.as_alice(), user=FakeMember(self.bob))
        self.assertIn("armor", ix.last_embed.description.lower())
        self.assertEqual((await self.bot.db.weapon_state(1, "glock_18"))["uses"], 0)

        await self.bot.db.update_user(1, last_rob=0)
        ix = await self.call(self.crime, "rob", self.as_alice(), user=FakeMember(self.bob))
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertIn("Glock 18", ix.last_embed.description)
        self.assertIn("+10%", ix.last_embed.description)
        self.assertEqual((await self.bot.db.weapon_state(1, "glock_18"))["uses"], 1)

    async def test_iteminfo_explains_both_weapons(self):
        ix = await self.call(self.economy, "item_info", self.as_alice(), item=choice("glock_18"))
        fields = {f.name: f.value for f in ix.last_embed.fields}
        self.assertIn("Wear & tear", fields)
        self.assertIn("Break chance", fields["Wear & tear"])
        self.assertIn("3rd shot 25%", fields["Wear & tear"])
        self.assertIn("automatically", fields["How to use it"])

        await self.bot.db.add_item(1, "ak47", 1)
        ix = await self.call(self.economy, "item_info", self.as_alice(), item=choice("ak47"))
        fields = {f.name: f.value for f in ix.last_embed.fields}
        self.assertEqual(fields["Type"], "Mythical")
        self.assertIn("Ammo & reload", fields)
        self.assertIn("Never breaks", fields["Ammo & reload"])
        self.assertIn(
            f"**{mechanics.AK47_AMMO}/{mechanics.AK47_AMMO}**",
            fields["Ammo & reload"],
        )

    # ------------------------------------------------------------------ jail

    async def test_jail_bustout_minigame(self):
        await self.jailed(self.alice)

        ix = await self.call(self.crime, "jail", self.as_alice())
        self.assertIn("Behind bars", ix.last_embed.title)

        ix = await self.call(self.crime, "bustout", self.as_alice())
        view = ix.last["view"]
        self.assertIsNotNone(view)
        self.assertEqual({c.label for c in view.children}, {"Pipe A", "Pipe B", "Pipe C"})
        self.assertIn("one pick", ix.last_embed.description)

        # one wrong pipe ends the attempt
        wrong = next(letter for letter in "ABC" if letter != view.correct)
        await view._guess(ix, wrong)
        row = await self.bot.db.get_user(1)
        self.assertTrue(mechanics.is_jailed(row))
        self.assertGreater(row["jailed_until"], mechanics.now_ts() + 600)
        self.assertTrue(view.done)
        self.assertTrue(all(child.disabled for child in view.children))

        # the right pipe stays out of reach on that view
        blocked = self.as_alice()
        await view._guess(blocked, view.correct)
        self.assertTrue(mechanics.is_jailed(await self.bot.db.get_user(1)))
        self.assertEqual(blocked.last["kind"], "response")

        # a fresh attempt is how you get out
        ix = await self.call(self.crime, "bustout", self.as_alice())
        view = ix.last["view"]
        await view._guess(ix, view.correct)
        self.assertFalse(mechanics.is_jailed(await self.bot.db.get_user(1)))

    async def test_bustout_view_rejects_other_users(self):
        await self.jailed(self.alice)
        ix = await self.call(self.crime, "bustout", self.as_alice())
        view = ix.last["view"]

        stranger_ix = FakeInteraction(self.guild, self.bob)
        await view._guess(stranger_ix, view.correct)
        # the guess was rejected, so Alice is still behind bars
        self.assertTrue(mechanics.is_jailed(await self.bot.db.get_user(1)))
        self.assertEqual(stranger_ix.last["kind"], "response")
        self.assertTrue(stranger_ix.last["ephemeral"])

    async def test_bustout_click_answers_first_and_only_then_reads_the_database(self):
        await self.jailed(self.alice)
        ix = await self.call(self.crime, "bustout", self.as_alice())
        view = ix.last["view"]
        wrong = next(letter for letter in "ABC" if letter != view.correct)

        order: list[str] = []
        edit = ix.response.edit_message
        read = self.bot.db.get_user

        async def watch_edit(**kwargs):
            order.append("answer")
            return await edit(**kwargs)

        async def watch_read(user_id: int):
            order.append("database")
            return await read(user_id)

        ix.response.edit_message = watch_edit
        self.bot.db.get_user = watch_read
        try:
            await view._guess(ix, wrong)
        finally:
            del ix.response.edit_message
            del self.bot.db.get_user

        self.assertEqual(order, ["answer", "database"])
        self.assertEqual(ix.last["kind"], "response.edit")
        self.assertEqual(ix.last["embed"].title, "⏳ Loading database")
        self.assertEqual(view.message.record["embed"].title, "Wrong pipe")
        self.assertTrue(view.done)
        self.assertTrue(all(child.disabled for child in view.children))

    async def test_bustout_click_survives_a_database_that_refuses(self):
        await self.jailed(self.alice)
        ix = await self.call(self.crime, "bustout", self.as_alice())
        view = ix.last["view"]

        async def explode(user_id: int) -> dict:
            raise sqlite3.OperationalError("database is locked")

        self.bot.db.get_user = explode
        try:
            await view._guess(ix, view.correct)
        finally:
            del self.bot.db.get_user

        self.assertEqual(ix.last["kind"], "response.edit")
        self.assertEqual(ix.last["embed"].title, "⏳ Loading database")
        result = view.message.record["embed"]
        self.assertEqual(result.title, "❌ That didn't go through")
        self.assertIn("database is locked", result.description)
        self.assertTrue(view.done)
        self.assertTrue(mechanics.is_jailed(await self.bot.db.get_user(1)))

    async def test_bail_frees_but_costs_money(self):
        await self.jailed(self.alice)
        ix = await self.call(self.crime, "bail", self.as_alice())
        self.assertFalse(ix.denied, ix.last_embed.description)
        row = await self.bot.db.get_user(1)
        self.assertFalse(mechanics.is_jailed(row))
        self.assertEqual(row["cash"], config.STARTING_CASH - mechanics.bail_cost(1))

    async def test_jailed_users_cannot_work(self):
        await self.jailed(self.alice)
        ix = await self.call(self.economy, "work", self.as_alice())
        self.assertTrue(ix.denied)
        self.assertIn("jail", ix.last_embed.description.lower())

    async def test_help_lists_commands(self):
        ix = FakeInteraction(self.guild, self.alice)
        await botmod.help_command.callback(ix)
        self.assertIn("/gamble", ix.last_embed.fields[2].value)
        self.assertIn("/sell", ix.last_embed.fields[1].value)

    # ------------------------------------------------------------------ owner

    async def test_owner_check_allows_only_the_owner(self):
        command = self.owner_cog.give_money
        self.assertTrue(await command._check_can_run(self.as_alice()))

        with self.assertRaises(app_commands.CheckFailure):
            await command._check_can_run(self.as_bob())

        config.OWNER_IDS.add(self.bob.id)
        try:
            self.assertTrue(await command._check_can_run(self.as_bob()))
        finally:
            config.OWNER_IDS.discard(self.bob.id)

    async def test_owner_give_and_take_money(self):
        ix = await self.call(
            self.owner_cog, "give_money", self.as_alice(), user=FakeMember(self.bob), amount=5000
        )
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertEqual((await self.bot.db.get_user(2))["cash"], config.STARTING_CASH + 5000)

        await self.call(
            self.owner_cog,
            "give_money",
            self.as_alice(),
            user=FakeMember(self.bob),
            amount=1000,
            where="bank",
        )
        self.assertEqual((await self.bot.db.get_user(2))["bank"], 1000)

        await self.call(
            self.owner_cog, "take_money", self.as_alice(), user=FakeMember(self.bob), amount=999_999
        )
        self.assertEqual((await self.bot.db.get_user(2))["cash"], 0)

        ix = await self.call(
            self.owner_cog, "take_money", self.as_alice(), user=FakeMember(self.bob), amount=1
        )
        self.assertTrue(ix.denied)

        await self.call(
            self.owner_cog,
            "take_money",
            self.as_alice(),
            user=FakeMember(self.bob),
            amount=999_999,
            where="bank",
        )
        self.assertEqual((await self.bot.db.get_user(2))["bank"], 0)

    async def test_owner_give_and_take_item(self):
        await self.call(
            self.owner_cog,
            "give_item",
            self.as_alice(),
            user=FakeMember(self.bob),
            item=choice("lockpick"),
            qty=3,
        )
        self.assertEqual(await self.bot.db.get_item_qty(2, "lockpick"), 3)

        await self.call(
            self.owner_cog,
            "take_item",
            self.as_alice(),
            user=FakeMember(self.bob),
            item=choice("lockpick"),
            qty=10,
        )
        self.assertEqual(await self.bot.db.get_item_qty(2, "lockpick"), 0)

        ix = await self.call(
            self.owner_cog, "take_item", self.as_alice(), user=FakeMember(self.bob), item=choice("vault")
        )
        self.assertTrue(ix.denied)

    async def test_owner_set_free_and_reset(self):
        await self.jailed(self.bob)
        ix = await self.call(
            self.owner_cog, "free", self.as_alice(), user=FakeMember(self.bob), clear_strikes=True
        )
        self.assertFalse(ix.denied, ix.last_embed.description)
        row = await self.bot.db.get_user(2)
        self.assertFalse(mechanics.is_jailed(row))
        self.assertEqual(row["jail_strikes"], 0)

        await self.call(
            self.owner_cog,
            "set_balances",
            self.as_alice(),
            user=FakeMember(self.bob),
            cash=42,
            bank=7,
        )
        row = await self.bot.db.get_user(2)
        self.assertEqual((row["cash"], row["bank"]), (42, 7))

        await self.call(
            self.owner_cog,
            "give_item",
            self.as_alice(),
            user=FakeMember(self.bob),
            item=choice("vault"),
            qty=2,
        )
        await self.call(self.owner_cog, "reset", self.as_alice(), user=FakeMember(self.bob))
        row = await self.bot.db.get_user(2)
        self.assertEqual((row["cash"], row["bank"]), (0, 0))
        self.assertEqual(row["streak"], 0)
        self.assertEqual(await self.bot.db.get_inventory(2), {})

    async def test_every_owner_subcommand_answers_privately(self):
        await self.jailed(self.bob)
        calls = (
            ("give_money", {"user": FakeMember(self.bob), "amount": 10}),
            ("take_money", {"user": FakeMember(self.bob), "amount": 10}),
            ("set_balances", {"user": FakeMember(self.bob), "cash": 5, "bank": 5}),
            ("give_item", {"user": FakeMember(self.bob), "item": choice("lockpick"), "qty": 1}),
            ("take_item", {"user": FakeMember(self.bob), "item": choice("lockpick"), "qty": 1}),
            ("free", {"user": FakeMember(self.bob), "clear_strikes": True}),
            ("reset", {"user": FakeMember(self.bob)}),
            ("reset_cooldowns", {"user": FakeMember(self.bob)}),
            ("hijack", {}),
        )
        for name, kwargs in calls:
            ix = await self.call(self.owner_cog, name, self.as_alice(), **kwargs)
            embed = ix.last.get("embed")
            detail = embed.description if embed is not None else ix.last.get("content")
            self.assertFalse(ix.denied, f"{name}: {detail}")
            self.assertTrue(ix.last.get("ephemeral"), f"{name} must answer privately")

    # ------------------------------------------------------------------ global wallet

    async def test_commands_allow_user_installs_and_every_context(self):
        contexts = self.bot.tree.allowed_contexts
        installs = self.bot.tree.allowed_installs
        self.assertTrue(contexts.guild and contexts.dm_channel and contexts.private_channel)
        self.assertTrue(installs.guild and installs.user)

        payload = self.economy.balance.to_dict(self.bot.tree)
        self.assertEqual(payload["contexts"], [0, 1, 2])
        self.assertEqual(payload["integration_types"], [0, 1])

    async def test_wallet_is_shared_between_servers_and_dms(self):
        ix = await self.call(self.economy, "deposit", self.as_alice(), amount="all")
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertEqual((await self.bot.db.get_user(1))["cash"], 0)

        ix = await self.call(self.economy, "withdraw", self.as_dm(), amount="100")
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertEqual((await self.bot.db.get_user(1))["cash"], 100)

        ix = await self.call(self.economy, "daily", self.as_dm())
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertGreater((await self.bot.db.get_user(1))["cash"], 100)

        ix = await self.call(self.economy, "balance", self.as_dm(guild_id=100))
        self.assertFalse(ix.denied, ix.last_embed.description)

    async def test_leaderboard_is_global_and_seeds_server_members(self):
        self.guild.members.append(FakeUser(3, "Carol"))
        await self.bot.db.adjust(2, cash=5000)

        ix = await self.call(self.economy, "leaderboard", self.as_alice())
        self.assertEqual(ix.sent[0]["kind"], "defer")
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertIn("Bob", ix.last_embed.description)
        self.assertIn("Carol", ix.last_embed.description)
        self.assertEqual((await self.bot.db.get_user(3))["cash"], config.STARTING_CASH)
        self.assertIn("Registered", ix.last_embed.footer.text)

        ix = await self.call(self.economy, "leaderboard", self.as_dm())
        self.assertIn("<@3>", ix.last_embed.description)

    async def test_register_is_private_and_seeds_the_server(self):
        self.guild.members.append(FakeUser(3, "Carol"))

        ix = await self.call(self.economy, "register", self.as_alice())
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertTrue(ix.last["ephemeral"])
        self.assertIn("**2** other member wallet(s)", ix.last_embed.description)
        self.assertIn("just for you", ix.last_embed.description)
        self.assertEqual((await self.bot.db.get_user(1))["cash"], config.STARTING_CASH)
        self.assertEqual((await self.bot.db.get_user(3))["cash"], config.STARTING_CASH)

        ix = await self.call(self.economy, "register", self.as_dm())
        self.assertTrue(ix.last["ephemeral"])
        self.assertNotIn("other member", ix.last_embed.description)

    async def test_register_says_everyone_is_already_covered(self):
        self.guild.members.append(FakeUser(3, "Carol"))

        first = await self.call(self.economy, "register", self.as_alice())
        self.assertIn("Also registered **2** other member wallet(s)", first.last_embed.description)

        second = await self.call(self.economy, "register", self.as_alice())
        self.assertFalse(second.denied, second.last_embed.description)
        self.assertNotIn("Also registered", second.last_embed.description)
        self.assertIn("All **2** other member(s) here already had a wallet", second.last_embed.description)
        self.assertIn("everyone here is covered", second.last_embed.description)

    async def test_register_logs_who_was_added_and_who_was_skipped(self):
        self.guild.members.append(FakeUser(3, "Carol"))

        with self.assertLogs("economy.register", level="INFO") as captured:
            await self.call(self.economy, "register", self.as_alice())
        line = captured.output[-1]
        self.assertIn("REGISTER by <@1>", line)
        self.assertIn("allowed=True", line)
        self.assertIn("added 2 wallet(s) 2, 3", line)
        self.assertIn("ignored 0 already registered", line)

        with self.assertLogs("economy.register", level="INFO") as captured:
            await self.call(self.economy, "register", self.as_alice())
        line = captured.output[-1]
        self.assertIn("added 0 wallet(s) -", line)
        self.assertIn("ignored 2 already registered", line)

    async def test_register_works_even_without_the_bot_in_the_server(self):
        async def missing_access(guild_id):
            raise discord.HTTPException(
                SimpleNamespace(status=403, reason="Missing Access"), "bot is not in this guild"
            )

        self.bot.member_ids = missing_access

        with self.assertLogs("economy.register", level="INFO") as captured:
            ix = await self.call(self.economy, "register", self.as_dm(guild_id=100))
        self.assertIn("member list unreadable", captured.output[-1])
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertTrue(ix.last["ephemeral"])
        self.assertIn("isn't in this server", ix.last_embed.description)
        self.assertNotIn("other member", ix.last_embed.description)
        row = await self.bot.db.get_user(1)
        self.assertEqual(row["cash"], config.STARTING_CASH)
        self.assertIsNone(await self.bot.db._fetchone("SELECT user_id FROM users WHERE user_id = ?", (2,)))

    def embed_field(self, embed: discord.Embed, fragment: str) -> str:
        return next(field.value for field in embed.fields if fragment in field.name)

    async def test_register_reports_the_bots_permissions_here(self):
        ix = self.as_alice()
        ix.app_permissions = discord.Permissions(administrator=True)
        ix = await self.call(self.economy, "register", ix)
        self.assertIn("Administrator", self.embed_field(ix.last_embed, "Bot permissions"))

        ix = self.as_alice()
        ix.app_permissions = discord.Permissions(manage_roles=True)
        ix = await self.call(self.economy, "register", ix)
        perms = self.embed_field(ix.last_embed, "Bot permissions")
        self.assertIn("Granted: manage roles", perms)
        self.assertIn("Missing", perms)
        self.assertIn("**send messages**", perms)
        self.assertIn("Timeout menu won't work", perms)

        ix = await self.call(self.economy, "register", self.as_dm())
        self.assertIn("Not in a server", self.embed_field(ix.last_embed, "Bot permissions"))

    async def test_register_lists_the_admin_commands_you_can_use(self):
        self.alice.guild_permissions = discord.Permissions(administrator=True)

        ix = await self.call(self.economy, "register", self.as_alice())
        value = self.embed_field(ix.last_embed, "Admin commands")
        self.assertIn(f"all **{len(config.OWNER_COMMANDS)}**", value)
        self.assertIn("`/make-role`", value)
        self.assertIn("`/owner`", value)
        self.assertIn("`Timeout`", value)
        self.assertNotIn("Administrator", value)

        value = await self.economy._admin_commands_value(self.as_bob())
        self.assertIn("None for you", value)
        self.assertIn("owner-only", value)
        self.assertIn("`/give-role`", value)
        self.assertNotIn(f"all **{len(config.OWNER_COMMANDS)}**", value)

    async def test_register_warns_when_you_are_not_an_admin_here(self):
        self.alice.guild_permissions = discord.Permissions()

        ix = await self.call(self.economy, "register", self.as_alice())

        value = self.embed_field(ix.last_embed, "Admin commands")
        self.assertIn("You need **Administrator** in this server", value)
        self.assertIn("`/make-role`", value)

    async def test_register_is_owner_only(self):
        self.assertEqual(
            self.economy.register.default_permissions, discord.Permissions(administrator=True)
        )

        with self.assertLogs("economy.register", level="INFO") as captured:
            ix = await self.call(self.economy, "register", self.as_bob())

        self.assertTrue(ix.denied, ix.last_embed.description)
        self.assertIn("owner only", ix.last_embed.description.lower())
        self.assertIn("allowed=False", captured.output[-1])
        self.assertIsNone(
            await self.bot.db._fetchone("SELECT user_id FROM users WHERE user_id = ?", (2,))
        )


    # ------------------------------------------------------------------ mythical items

    async def test_mythical_items_stay_out_of_the_shop(self):
        ix = await self.call(self.economy, "shop", self.as_alice())
        names = [field.name for field in ix.last_embed.fields]
        self.assertTrue(any("Lockpick" in name for name in names), names)
        for myth in ("Phoenix Feather", "Star Shard", "Time Turner"):
            self.assertFalse(any(myth in name for name in names), names)

        ix = await self.call(self.economy, "buy", self.as_alice(), item=choice("phoenix_feather"), qty=1)
        self.assertTrue(ix.denied)
        self.assertEqual(await self.bot.db.get_item_qty(1, "phoenix_feather"), 0)
        self.assertEqual((await self.bot.db.get_user(1))["cash"], config.STARTING_CASH)

    async def test_mythical_items_have_real_effects(self):
        await self.jailed(self.alice, seconds=600, strikes=3)
        await self.bot.db.add_item(1, "phoenix_feather", 1)
        ix = await self.call(self.economy, "use", self.as_alice(), item=choice("phoenix_feather"))
        self.assertFalse(ix.denied, ix.last_embed.description)
        row = await self.bot.db.get_user(1)
        self.assertFalse(mechanics.is_jailed(row))
        self.assertEqual(row["jail_strikes"], 0)
        self.assertEqual(await self.bot.db.get_item_qty(1, "phoenix_feather"), 0)

        await self.bot.db.add_item(1, "star_shard", 1)
        ix = await self.call(self.economy, "use", self.as_alice(), item=choice("star_shard"))
        self.assertFalse(ix.denied, ix.last_embed.description)
        row = await self.bot.db.get_user(1)
        self.assertEqual(row["luck_charges"], 3 * mechanics.GAMBLE_LUCK_CHARGES)
        self.assertEqual(await self.bot.db.get_item_qty(1, "star_shard"), 0)

        now = mechanics.now_ts()
        await self.bot.db.update_user(
            1,
            last_daily=now,
            last_work=now,
            last_fish=now,
            last_gamble=now,
            last_crime=now,
            last_rob=now,
            last_heist=now,
        )
        await self.bot.db.add_item(1, "time_turner", 1)
        ix = await self.call(self.economy, "use", self.as_alice(), item=choice("time_turner"))
        self.assertFalse(ix.denied, ix.last_embed.description)
        row = await self.bot.db.get_user(1)
        for key in ("last_daily", "last_work", "last_fish", "last_gamble", "last_crime", "last_rob", "last_heist"):
            self.assertEqual(row[key], 0, key)
        self.assertEqual(await self.bot.db.get_item_qty(1, "time_turner"), 0)

    async def test_loaded_dice_is_a_secret_tier_item(self):
        ix = await self.call(self.economy, "shop", self.as_alice())
        names = [field.name for field in ix.last_embed.fields]
        self.assertTrue(any("Lockpick" in name for name in names), names)
        self.assertFalse(any("Loaded Dice" in name for name in names), names)

        ix = await self.call(self.economy, "item_info", self.as_alice(), item=choice("loaded_dice"))
        fields = {f.name: f.value for f in ix.last_embed.fields}
        self.assertEqual(fields["Type"], "Secret")
        self.assertEqual(ix.last_embed.color.value, utils.SECRET)
        self.assertIn("Never sold", fields["How to get it"])

        ix = await self.call(self.economy, "buy", self.as_alice(), item=choice("loaded_dice"), qty=1)
        self.assertTrue(ix.denied)
        self.assertEqual(await self.bot.db.get_item_qty(1, "loaded_dice"), 0)

        await self.bot.db.add_item(1, "loaded_dice", 1)
        ix = await self.call(self.economy, "sell", self.as_alice(), item=choice("loaded_dice"))
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertIn("secret gear holds its full value", ix.last_embed.description)
        self.assertEqual(
            (await self.bot.db.get_user(1))["cash"],
            config.STARTING_CASH + config.ITEMS["loaded_dice"]["price"],
        )

    async def test_loaded_dice_rigs_exactly_one_gamble(self):
        await self.bot.db.add_item(1, "loaded_dice", 1)
        ix = await self.call(self.economy, "use", self.as_alice(), item=choice("loaded_dice"))
        self.assertFalse(ix.denied, ix.last_embed.description)
        row = await self.bot.db.get_user(1)
        self.assertEqual(row["rigged_gamble"], 1)
        self.assertEqual(await self.bot.db.get_item_qty(1, "loaded_dice"), 0)

        ix = await self.call(self.economy, "balance", self.as_alice())
        status = next((f.value for f in ix.last_embed.fields if f.name == "Status"), "")
        self.assertIn("Loaded Dice", status)

        await self.bot.db.add_item(1, "loaded_dice", 1)
        ix = await self.call(self.economy, "use", self.as_alice(), item=choice("loaded_dice"))
        self.assertTrue(ix.denied, "one roll is already rigged")
        self.assertEqual(await self.bot.db.get_item_qty(1, "loaded_dice"), 1)

        ix = await self.call(self.gambling, "gamble", self.as_alice(), amount="50")
        self.assertFalse(ix.denied, ix.last_embed and ix.last_embed.description)
        row = await self.bot.db.get_user(1)
        self.assertEqual(row["rigged_gamble"], 0)
        self.assertEqual(row["cash"], config.STARTING_CASH + 50)  # stake back twice over
        self.assertIn("Loaded Dice spent", ix.last_embed.description)

        await self.call(self.gambling, "gamble", self.as_alice(), amount="50")
        row = await self.bot.db.get_user(1)
        self.assertEqual(row["rigged_gamble"], 0)
        self.assertIn(
            row["cash"],
            (config.STARTING_CASH, config.STARTING_CASH + 100, config.STARTING_CASH + 250),
        )

    async def test_new_normal_items_are_sold_in_the_shop(self):
        ix = await self.call(self.economy, "shop", self.as_alice())
        names = [field.name for field in ix.last_embed.fields]
        for want in ("Hot Coffee", "Worm Bait", "Fishing Net"):
            self.assertTrue(any(want in name for name in names), names)

        await self.bot.db.adjust(1, cash=2000)
        cash = (await self.bot.db.get_user(1))["cash"]
        ix = await self.call(self.economy, "buy", self.as_alice(), item=choice("fishing_net"), qty=1)
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertEqual(await self.bot.db.get_item_qty(1, "fishing_net"), 1)
        self.assertEqual(
            (await self.bot.db.get_user(1))["cash"],
            cash - config.ITEMS["fishing_net"]["price"],
        )
        self.assertEqual(mechanics.sell_price("fishing_net"), 900)
        self.assertEqual(mechanics.sell_price("coffee"), 150)
        self.assertEqual(mechanics.sell_price("worm_bait"), 175)

    async def test_new_tiered_items_stay_out_of_the_shop(self):
        ix = await self.call(self.economy, "shop", self.as_alice())
        names = [field.name for field in ix.last_embed.fields]
        for hidden in ("Moonwater Vial", "Poseidon", "Kraken Scale", "VIP Card"):
            self.assertFalse(any(hidden in name for name in names), names)

        await self.bot.db.adjust(1, cash=1_000_000)
        for item_id, tier, color in (
            ("moonwater_vial", "Mythical", utils.PURPLE),
            ("poseidon_trident", "Mythical", utils.PURPLE),
            ("kraken_scale", "Secret", utils.SECRET),
            ("vip_card", "Secret", utils.SECRET),
        ):
            self.assertEqual(config.rarity(config.ITEMS[item_id]), tier)
            ix = await self.call(self.economy, "item_info", self.as_alice(), item=choice(item_id))
            fields = {f.name: f.value for f in ix.last_embed.fields}
            self.assertEqual(fields["Type"], tier)
            self.assertEqual(ix.last_embed.color.value, color)
            self.assertIn("`/fish`", fields["How to get it"])
            self.assertIn("Never sold", fields["How to get it"])

            cash = (await self.bot.db.get_user(1))["cash"]
            ix = await self.call(self.economy, "buy", self.as_alice(), item=choice(item_id), qty=1)
            self.assertTrue(ix.denied)
            self.assertEqual(await self.bot.db.get_item_qty(1, item_id), 0)
            self.assertEqual((await self.bot.db.get_user(1))["cash"], cash)

            await self.bot.db.add_item(1, item_id, 1)
            ix = await self.call(self.economy, "sell", self.as_alice(), item=choice(item_id))
            self.assertFalse(ix.denied, ix.last_embed.description)
            self.assertIn("holds its full value", ix.last_embed.description)
            self.assertEqual(
                (await self.bot.db.get_user(1))["cash"],
                cash + config.ITEMS[item_id]["price"],
            )

    async def test_coffee_halves_the_fish_cooldown(self):
        await self.bot.db.add_item(1, "coffee", 1)
        ix = await self.call(self.economy, "use", self.as_alice(), item=choice("coffee"))
        self.assertTrue(ix.denied, "nothing to cut when /fish is ready")
        self.assertEqual(await self.bot.db.get_item_qty(1, "coffee"), 1)

        now = mechanics.now_ts()
        await self.bot.db.update_user(1, last_fish=now - (config.FISH_COOLDOWN - 200))
        before = (await self.bot.db.get_user(1))["last_fish"]
        ix = await self.call(self.economy, "use", self.as_alice(), item=choice("coffee"))
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertIn("Wide awake", ix.last_embed.title)
        after = await self.bot.db.get_user(1)
        self.assertIn(before - after["last_fish"], (99, 100))
        remaining = mechanics.cooldown_remaining(after, "last_fish", config.FISH_COOLDOWN)
        self.assertTrue(95 <= remaining <= 105, remaining)
        self.assertEqual(await self.bot.db.get_item_qty(1, "coffee"), 0)

    async def test_worm_bait_stocks_three_guaranteed_bites(self):
        await self.bot.db.add_item(1, "worm_bait", 1)
        ix = await self.call(self.economy, "use", self.as_alice(), item=choice("worm_bait"))
        self.assertFalse(ix.denied, ix.last_embed.description)
        row = await self.bot.db.get_user(1)
        self.assertEqual(row["bait_charges"], mechanics.FISH_BAIT_CHARGES)
        self.assertEqual(await self.bot.db.get_item_qty(1, "worm_bait"), 0)

        ix = await self.call(self.economy, "balance", self.as_alice())
        status = next((f.value for f in ix.last_embed.fields if f.name == "Status"), "")
        self.assertIn("Bait charges: **3**", status)

        await self.bot.db.add_item(1, "worm_bait", 1)
        await self.call(self.economy, "use", self.as_alice(), item=choice("worm_bait"))
        self.assertEqual(
            (await self.bot.db.get_user(1))["bait_charges"], 2 * mechanics.FISH_BAIT_CHARGES
        )

    async def test_moonwater_vial_clears_every_cooldown_and_stocks_bait(self):
        now = mechanics.now_ts()
        await self.bot.db.get_user(1)
        await self.bot.db.update_user(
            1,
            last_daily=now,
            last_work=now,
            last_fish=now,
            last_gamble=now,
            last_crime=now,
            last_rob=now,
            last_heist=now,
        )
        await self.bot.db.add_item(1, "moonwater_vial", 1)
        ix = await self.call(self.economy, "use", self.as_alice(), item=choice("moonwater_vial"))
        self.assertFalse(ix.denied, ix.last_embed.description)
        row = await self.bot.db.get_user(1)
        for key in (
            "last_daily",
            "last_work",
            "last_fish",
            "last_gamble",
            "last_crime",
            "last_rob",
            "last_heist",
        ):
            self.assertEqual(row[key], 0, key)
        self.assertEqual(row["bait_charges"], mechanics.FISH_MOONWATER_CHARGES)
        self.assertEqual(await self.bot.db.get_item_qty(1, "moonwater_vial"), 0)

    async def test_kraken_scale_arms_one_jackpot_cast(self):
        await self.bot.db.add_item(1, "kraken_scale", 1)
        ix = await self.call(self.economy, "use", self.as_alice(), item=choice("kraken_scale"))
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertEqual(ix.last_embed.color.value, utils.SECRET)
        row = await self.bot.db.get_user(1)
        self.assertEqual(row["fish_jackpot"], 1)
        self.assertEqual(await self.bot.db.get_item_qty(1, "kraken_scale"), 0)

        await self.bot.db.add_item(1, "kraken_scale", 1)
        ix = await self.call(self.economy, "use", self.as_alice(), item=choice("kraken_scale"))
        self.assertTrue(ix.denied, "one jackpot is already armed")
        self.assertEqual(await self.bot.db.get_item_qty(1, "kraken_scale"), 1)

        ix = await self.call(self.economy, "balance", self.as_alice())
        status = next((f.value for f in ix.last_embed.fields if f.name == "Status"), "")
        self.assertIn("Kraken summoned", status)

        start = row["cash"]
        with mock.patch.object(mechanics, "fish_item_drop", return_value=None):
            ix = await self.call(self.economy, "fish", self.as_alice())
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertIn("Secret Kraken", ix.last_embed.description)
        self.assertIn(f"{mechanics.FISH_KRAKEN_JACKPOT:,}", ix.last_embed.description)
        after = await self.bot.db.get_user(1)
        self.assertEqual(after["fish_jackpot"], 0)
        self.assertEqual(after["cash"], start + mechanics.FISH_KRAKEN_JACKPOT)

    async def test_vip_card_waives_the_bank_tax_while_owned(self):
        await self.bot.db.add_item(1, "vip_card", 1)
        await self.bot.db.adjust(1, cash=2000)
        ix = await self.call(self.economy, "deposit", self.as_alice(), amount="1000")
        self.assertFalse(ix.denied, ix.last_embed.description)
        row = await self.bot.db.get_user(1)
        self.assertEqual(row["cash"], config.STARTING_CASH + 1000)
        self.assertEqual(row["bank"], 1000)
        self.assertIn("VIP Card waived the bank tax", ix.last_embed.description)
        self.assertEqual(await self.bot.db.get_item_qty(1, "vip_card"), 1)

        await self.bot.db.adjust(1, cash=2000)
        await self.bot.db.remove_item(1, "vip_card", 1)
        ix = await self.call(self.economy, "deposit", self.as_alice(), amount="1000")
        self.assertFalse(ix.denied, ix.last_embed.description)
        row = await self.bot.db.get_user(1)
        self.assertEqual(row["bank"], 1000 + 1000 - mechanics.bank_tax(1000))
        self.assertIn("Bank tax", ix.last_embed.description)

    # ------------------------------------------------------------------ fish

    def fish_roll(self, *, tier="Common", name="Minnow", coins=100, caught=True):
        return {
            "key": "test",
            "name": name,
            "emoji": "🐟",
            "tier": tier,
            "coins": coins,
            "caught": caught,
        }

    async def test_fish_catches_pays_starts_cooldown_and_blocks_jail(self):
        self.assertIn("/fish", "\n".join(body for _, body in botmod.HELP_SECTIONS))
        ix = FakeInteraction(self.guild, self.alice)
        await botmod.help_command.callback(ix)
        self.assertIn("/fish", "".join(f.value for f in ix.last_embed.fields))

        await self.jailed(self.alice, seconds=300)
        ix = await self.call(self.economy, "fish", self.as_alice())
        self.assertTrue(ix.denied)
        self.assertIn("jail", ix.last_embed.description.lower())
        await self.bot.db.update_user(1, jailed_until=0)

        caught = self.fish_roll()
        before = mechanics.now_ts()
        with mock.patch.object(mechanics, "fish_catch", return_value=caught) as rolled, mock.patch.object(
            mechanics, "fish_item_drop", return_value=None
        ):
            ix = await self.call(self.economy, "fish", self.as_alice())
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertIn("Common Minnow", ix.last_embed.description)
        self.assertIn("100", ix.last_embed.description)
        self.assertEqual(
            rolled.call_args.kwargs, {"bait": False, "trident": False, "jackpot": False}
        )
        row = await self.bot.db.get_user(1)
        self.assertEqual(row["cash"], config.STARTING_CASH + 100)
        self.assertGreaterEqual(row["last_fish"], before)

        ix = await self.call(self.economy, "fish", self.as_alice())
        self.assertTrue(ix.denied)
        self.assertIn("/fish", ix.last_embed.description)

    async def test_fish_miss_costs_nothing_but_uses_the_cast(self):
        miss = self.fish_roll(tier="Miss", name="Old Boot", coins=0, caught=False)
        with mock.patch.object(mechanics, "fish_catch", return_value=miss), mock.patch.object(
            mechanics, "fish_item_drop", return_value=None
        ):
            ix = await self.call(self.economy, "fish", self.as_alice())
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertEqual(ix.last_embed.title, "🎣 Nothing on the hook")
        self.assertIn("An old boot surfaces", ix.last_embed.description)
        row = await self.bot.db.get_user(1)
        self.assertEqual(row["cash"], config.STARTING_CASH)
        self.assertGreater(row["last_fish"], 0)

    async def test_fish_gear_adds_payout_and_drops_items(self):
        catch = self.fish_roll(tier="Rare", name="Tuna", coins=200)
        await self.bot.db.add_item(1, "fishing_net", 1)
        with mock.patch.object(mechanics, "fish_catch", return_value=catch), mock.patch.object(
            mechanics, "fish_item_drop", return_value="worm_bait"
        ):
            ix = await self.call(self.economy, "fish", self.as_alice())
        self.assertIn("250", ix.last_embed.description)
        self.assertIn("Fishing Net added +25%", ix.last_embed.description)
        self.assertIn("Worm Bait", ix.last_embed.description)
        self.assertEqual(await self.bot.db.get_item_qty(1, "worm_bait"), 1)
        self.assertEqual((await self.bot.db.get_user(1))["cash"], config.STARTING_CASH + 250)

        await self.bot.db.update_user(1, last_fish=0)
        await self.bot.db.add_item(1, "poseidon_trident", 1)
        with mock.patch.object(mechanics, "fish_catch", return_value=catch) as rolled, mock.patch.object(
            mechanics, "fish_item_drop", return_value=None
        ):
            ix = await self.call(self.economy, "fish", self.as_alice())
        self.assertTrue(rolled.call_args.kwargs["trident"])
        self.assertIn("450", ix.last_embed.description)
        self.assertIn("Poseidon's Trident doubled the haul", ix.last_embed.description)
        self.assertEqual((await self.bot.db.get_user(1))["cash"], config.STARTING_CASH + 250 + 450)

    async def test_fish_spends_one_bait_charge_per_cast(self):
        await self.bot.db.get_user(1)
        await self.bot.db.update_user(1, bait_charges=2)
        catch = self.fish_roll(tier="Uncommon", name="Salmon", coins=120)
        with mock.patch.object(mechanics, "fish_catch", return_value=catch) as rolled, mock.patch.object(
            mechanics, "fish_item_drop", return_value=None
        ):
            await self.call(self.economy, "fish", self.as_alice())
            self.assertTrue(rolled.call_args.kwargs["bait"])
            self.assertEqual((await self.bot.db.get_user(1))["bait_charges"], 1)
            await self.bot.db.update_user(1, last_fish=0)
            await self.call(self.economy, "fish", self.as_alice())
            self.assertTrue(rolled.call_args.kwargs["bait"])
            self.assertEqual((await self.bot.db.get_user(1))["bait_charges"], 0)
            await self.bot.db.update_user(1, last_fish=0)
            await self.call(self.economy, "fish", self.as_alice())
            self.assertFalse(rolled.call_args.kwargs["bait"])
        self.assertEqual((await self.bot.db.get_user(1))["bait_charges"], 0)

    # ------------------------------------------------------------------ auction

    async def test_auction_create_bid_and_settle(self):
        ix = await self.call_auction(
            "create", self.as_alice(), item=choice("lockpick"), qty=2, starting_bid=100, duration=30
        )
        self.assertTrue(ix.denied, "Alice has no lockpicks yet")

        await self.bot.db.add_item(1, "lockpick", 2)
        ix = await self.call_auction(
            "create", self.as_alice(), item=choice("lockpick"), qty=2, starting_bid=100, duration=30
        )
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertIn("#1", ix.last_embed.description)
        self.assertEqual(await self.bot.db.get_item_qty(1, "lockpick"), 0)

        ix = await self.call_auction("list", self.as_alice())
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertIn("#1", ix.last_embed.description)
        self.assertIn("<@1>", ix.last_embed.description)

        ix = await self.call_auction("bid", self.as_bob(), auction=1, amount=50)
        self.assertTrue(ix.denied, "bid below the starting bid")

        ix = await self.call_auction("bid", self.as_bob(), auction=1, amount=100)
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertEqual((await self.bot.db.get_user(2))["cash"], config.STARTING_CASH - 100)

        ix = await self.call_auction("bid", self.as_alice(), auction=1, amount=200)
        self.assertTrue(ix.denied, "the seller cannot bid on their own auction")

        await self.bot.db.adjust(3, cash=-490)
        carol_ix = FakeInteraction(self.guild, FakeUser(3, "Carol"), client=self.fake_client)
        ix = await self.call_auction("bid", carol_ix, auction=1, amount=100)
        self.assertTrue(ix.denied, "bid higher than the wallet allows")

        await self.bot.db.adjust(3, cash=2000)
        ix = await self.call_auction("bid", carol_ix, auction=1, amount=150)
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertEqual((await self.bot.db.get_user(2))["cash"], config.STARTING_CASH)
        self.assertEqual((await self.bot.db.get_user(3))["cash"], config.STARTING_CASH - 490 + 2000 - 150)

        ix = await self.call_auction("cancel", self.as_alice(), auction=1)
        self.assertTrue(ix.denied, "cannot cancel once bids are in")

        await self.bot.db._execute(
            "UPDATE auctions SET ends_at = ? WHERE id = 1", (mechanics.now_ts() - 1,)
        )
        self.assertEqual(await self.auction_cog._settle_due(), 1)

        self.assertIsNone(await self.bot.db.get_auction(1))
        self.assertEqual(await self.bot.db.get_item_qty(3, "lockpick"), 2)
        self.assertEqual((await self.bot.db.get_user(1))["cash"], config.STARTING_CASH + 150)
        embed = self.channel.sent[-1]["embed"]
        self.assertIn("Auction closed", embed.title)
        self.assertIn("<@3>", embed.description)
        self.assertIn("150", embed.description)

    async def test_auction_cancel_and_bidless_settle_return_the_items(self):
        await self.bot.db.add_item(1, "body_armor", 1)
        ix = await self.call_auction(
            "create", self.as_alice(), item=choice("body_armor"), qty=1, starting_bid=50, duration=10
        )
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertEqual(await self.bot.db.get_item_qty(1, "body_armor"), 0)

        ix = await self.call_auction("cancel", self.as_bob(), auction=1)
        self.assertTrue(ix.denied, "only the seller can cancel")

        ix = await self.call_auction("cancel", self.as_alice(), auction=1)
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertEqual(await self.bot.db.get_item_qty(1, "body_armor"), 1)
        self.assertIsNone(await self.bot.db.get_auction(1))

        ix = await self.call_auction("bid", self.as_bob(), auction=1, amount=50)
        self.assertTrue(ix.denied, "the auction is gone")

        await self.bot.db.add_item(1, "vault", 1)
        ix = await self.call_auction(
            "create", self.as_alice(), item=choice("vault"), qty=1, starting_bid=50, duration=5
        )
        self.assertFalse(ix.denied, ix.last_embed.description)

        open_sales = await self.bot.db.active_auctions()
        self.assertEqual(len(open_sales), 1)
        auction_id = open_sales[0]["id"]

        ix = await self.call_auction("bid", self.as_alice(), auction=auction_id, amount=50)
        self.assertTrue(ix.denied, "Alice cannot bid on her own auction")

        await self.bot.db._execute(
            "UPDATE auctions SET ends_at = ? WHERE id = ?", (mechanics.now_ts() - 1, auction_id)
        )
        self.assertEqual(await self.auction_cog._settle_due(), 1)
        self.assertEqual(await self.bot.db.get_item_qty(1, "vault"), 1)
        embed = self.channel.sent[-1]["embed"]
        self.assertIn("Nobody bid", embed.description)

    async def test_auction_list_is_empty_without_open_sales(self):
        ix = await self.call_auction("list", self.as_alice())
        self.assertTrue(ix.denied)
        self.assertIn("auction", ix.last_embed.description.lower())

    async def test_raising_your_own_bid_only_costs_the_difference(self):
        await self.bot.db.add_item(1, "energy_drink", 1)
        ix = await self.call_auction(
            "create", self.as_alice(), item=choice("energy_drink"), qty=1, starting_bid=100, duration=60
        )
        self.assertFalse(ix.denied, ix.last_embed.description)

        ix = await self.call_auction("bid", self.as_bob(), auction=1, amount=100)
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertEqual((await self.bot.db.get_user(2))["cash"], config.STARTING_CASH - 100)

        await self.bot.db.adjust(2, cash=-250)
        self.assertEqual((await self.bot.db.get_user(2))["cash"], 150)

        ix = await self.call_auction("bid", self.as_bob(), auction=1, amount=200)
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertEqual((await self.bot.db.get_user(2))["cash"], 50)

        row = await self.bot.db.get_auction(1)
        self.assertEqual((row["current_bid"], row["bidder_id"]), (200, 2))

    # ------------------------------------------------------------------ giveaway

    async def test_giveaway_buebs_are_escrowed_and_announced(self):
        ix = await self.call_giveaway("buebs", self.as_alice(), amount=200, duration=30, winners=1)
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertEqual((await self.bot.db.get_user(1))["cash"], config.STARTING_CASH - 200)

        announcement = self.channel.sent[-1]
        self.assertIn("Giveaway #1", announcement["embed"].title)
        self.assertEqual(announcement["embed"].fields[0].value, coins(200))
        self.assertIsNotNone(announcement["view"])

        open_rows = await self.bot.db.open_giveaways()
        self.assertEqual(len(open_rows), 1)
        self.assertEqual(open_rows[0]["message_id"], self.channel.next_message_id - 1)

        ix = await self.call_giveaway("list", self.as_bob())
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertIn("#1", ix.last_embed.description)

    async def test_giveaway_list_is_empty_without_open_raffles(self):
        ix = await self.call_giveaway("list", self.as_alice())
        self.assertTrue(ix.denied)

    async def test_giveaway_list_carries_an_enter_button_per_raffle(self):
        await self.call_giveaway("buebs", self.as_alice(), amount=100, duration=30, winners=1)
        await self.call_giveaway("buebs", self.as_bob(), amount=50, duration=45, winners=1)

        ix = await self.call_giveaway("list", self.as_alice())
        self.assertFalse(ix.denied, ix.last_embed.description)

        view = ix.last["view"]
        self.assertTrue(view.is_persistent())
        self.assertEqual([button.custom_id for button in view.children], ["giveaway:enter:1", "giveaway:enter:2"])
        self.assertEqual([button.label for button in view.children], ["🎉 Enter #1", "🎉 Enter #2"])

    async def test_giveaway_list_button_enters_that_raffle(self):
        await self.call_giveaway("buebs", self.as_alice(), amount=100, duration=30, winners=1)
        await self.call_giveaway("buebs", self.as_bob(), amount=50, duration=45, winners=1)
        ix = await self.call_giveaway("list", self.as_alice())
        button = ix.last["view"].children[1]

        press = self.enter_ix(FakeUser(3, "Carol"), 9999)
        await button.callback(press)

        self.assertIn("You're in", press.last["content"])
        self.assertEqual(await self.bot.db.giveaway_entries(1), [])
        self.assertEqual(await self.bot.db.giveaway_entries(2), [3])

    async def test_giveaway_list_button_says_over_once_the_raffle_ends(self):
        await self.call_giveaway("buebs", self.as_alice(), amount=100, duration=30, winners=1)
        ix = await self.call_giveaway("list", self.as_alice())
        button = ix.last["view"].children[0]

        await self.bot.db._execute("UPDATE giveaways SET ends_at = ?", (mechanics.now_ts() - 1,))
        await self.giveaway_cog._draw_due()

        press = self.enter_ix(self.bob, 9999)
        await button.callback(press)
        self.assertIn("over", press.last["content"])

    def restart_view_registrations(self) -> None:
        """A fresh process starts with nothing in the view store but what __init__ adds."""
        self.bot._connection._view_store._views.pop(None, None)
        self.bot.add_view(self.giveaway_cog.view)

    async def test_giveaway_list_buttons_come_back_after_a_restart(self):
        await self.call_giveaway("buebs", self.as_alice(), amount=100, duration=30, winners=1)
        self.restart_view_registrations()

        await self.giveaway_cog.cog_load()

        custom_ids = {
            item.custom_id
            for view in self.bot._connection.persistent_views
            for item in view.children
        }
        self.assertIn("giveaway:enter", custom_ids)
        self.assertIn("giveaway:enter:1", custom_ids)

    async def test_giveaway_refuses_a_prize_the_host_cannot_cover(self):
        ix = await self.call_giveaway("buebs", self.as_alice(), amount=10_000, duration=10, winners=1)
        self.assertTrue(ix.denied)
        self.assertEqual((await self.bot.db.get_user(1))["cash"], config.STARTING_CASH)
        self.assertEqual(await self.bot.db.open_giveaways(), [])

    async def test_giveaway_needs_a_server(self):
        ix = await self.call_giveaway("buebs", self.as_dm(), amount=100, duration=10, winners=1)
        self.assertTrue(ix.denied)

    async def test_giveaway_item_and_custom_prizes(self):
        await self.bot.db.add_item(1, "lockpick", 2)
        ix = await self.call_giveaway(
            "item", self.as_alice(), item=choice("lockpick"), qty=2, duration=10, winners=1
        )
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertEqual(await self.bot.db.get_item_qty(1, "lockpick"), 0)
        self.assertIn("2x", self.channel.sent[-1]["embed"].fields[0].value)

        ix = await self.call_giveaway(
            "item", self.as_alice(), item=choice("lockpick"), qty=1, duration=10, winners=1
        )
        self.assertTrue(ix.denied, "the lockpicks are already escrowed")

        ix = await self.call_giveaway(
            "item", self.as_alice(), item=choice("body_armor"), qty=1, duration=10, winners=3
        )
        self.assertTrue(ix.denied, "one item cannot be split three ways")

        ix = await self.call_giveaway(
            "custom", self.as_alice(), prize="1 air particle", duration=10, winners=1
        )
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertEqual(self.channel.sent[-1]["embed"].fields[0].value, "1 air particle")

    async def test_giveaway_button_takes_entries(self):
        await self.call_giveaway("buebs", self.as_alice(), amount=100, duration=30, winners=1)
        message_id = self.channel.next_message_id - 1

        ix = await self.press_enter(self.enter_ix(self.bob, message_id))
        self.assertIn("You're in", ix.last["content"])
        self.assertEqual(await self.bot.db.giveaway_entries(1), [2])

        ix = await self.press_enter(self.enter_ix(self.bob, message_id))
        self.assertIn("already in", ix.last["content"])

        ix = await self.press_enter(self.enter_ix(FakeUser(3, "Carol"), message_id))
        self.assertIn("**2**", ix.last["content"])
        self.assertEqual(await self.bot.db.giveaway_entries(1), [2, 3])

        posted = self.channel.messages[message_id].record["embed"]
        entrants = {f.name: f.value for f in posted.fields}
        self.assertIn("**2**", entrants["Entrants"])

        ix = await self.call_giveaway("list", self.as_bob())
        self.assertIn("2 entered", ix.last_embed.description)

    async def test_giveaway_button_rejects_the_host_bots_and_dead_raffles(self):
        await self.call_giveaway("buebs", self.as_alice(), amount=100, duration=30, winners=1)
        message_id = self.channel.next_message_id - 1

        ix = await self.press_enter(self.enter_ix(self.alice, message_id))
        self.assertIn("hosting", ix.last["content"])
        self.assertEqual(await self.bot.db.giveaway_entries(1), [])

        ix = await self.press_enter(self.enter_ix(FakeUser(9, "Bot", bot_flag=True), message_id))
        self.assertIn("Bots", ix.last["content"])

        ix = await self.press_enter(self.enter_ix(self.bob, 999))
        self.assertIn("over", ix.last["content"])

        await self.call_giveaway("cancel", self.as_alice(), giveaway=1)
        ix = await self.press_enter(self.enter_ix(self.bob, message_id))
        self.assertIn("over", ix.last["content"])

    async def test_giveaway_draw_splits_the_prize_between_winners(self):
        await self.call_giveaway("buebs", self.as_alice(), amount=105, duration=30, winners=2)
        message_id = self.channel.next_message_id - 1
        await self.press_enter(self.enter_ix(self.bob, message_id))
        await self.press_enter(self.enter_ix(FakeUser(3, "Carol"), message_id))

        await self.bot.db._execute("UPDATE giveaways SET ends_at = ?", (mechanics.now_ts() - 1,))
        self.assertEqual(await self.giveaway_cog._draw_due(), 1)

        self.assertEqual((await self.bot.db.get_user(2))["cash"], config.STARTING_CASH + 52)
        self.assertEqual((await self.bot.db.get_user(3))["cash"], config.STARTING_CASH + 52)
        self.assertEqual((await self.bot.db.get_user(1))["cash"], config.STARTING_CASH - 105 + 1)

        embed = self.channel.sent[-1]["embed"]
        self.assertIn("Giveaway drawn", embed.title)
        self.assertIn("<@2>", embed.description)
        self.assertIn("<@3>", embed.description)
        self.assertEqual(await self.bot.db.open_giveaways(), [])

    async def test_giveaway_draw_hands_the_item_to_the_winner(self):
        await self.bot.db.add_item(1, "vault", 1)
        await self.call_giveaway(
            "item", self.as_alice(), item=choice("vault"), qty=1, duration=30, winners=1
        )
        message_id = self.channel.next_message_id - 1
        await self.press_enter(self.enter_ix(self.bob, message_id))

        await self.bot.db._execute("UPDATE giveaways SET ends_at = ?", (mechanics.now_ts() - 1,))
        self.assertEqual(await self.giveaway_cog._draw_due(), 1)

        self.assertEqual(await self.bot.db.get_item_qty(2, "vault"), 1)
        self.assertEqual(await self.bot.db.get_item_qty(1, "vault"), 0)
        self.assertIn("1x", self.channel.sent[-1]["embed"].description)

    async def test_giveaway_with_nobody_entering_goes_back_to_the_host(self):
        await self.call_giveaway("buebs", self.as_alice(), amount=300, duration=30, winners=1)
        await self.bot.db._execute("UPDATE giveaways SET ends_at = ?", (mechanics.now_ts() - 1,))
        self.assertEqual(await self.giveaway_cog._draw_due(), 1)

        self.assertEqual((await self.bot.db.get_user(1))["cash"], config.STARTING_CASH)
        embed = self.channel.sent[-1]["embed"]
        self.assertIn("Nobody entered", embed.description)
        self.assertIn("<@1>", embed.description)

    async def test_giveaway_button_cannot_enter_after_the_draw(self):
        await self.call_giveaway("buebs", self.as_alice(), amount=100, duration=30, winners=1)
        message_id = self.channel.next_message_id - 1
        await self.bot.db._execute("UPDATE giveaways SET ends_at = ?", (mechanics.now_ts() - 1,))
        await self.giveaway_cog._draw_due()

        ix = await self.press_enter(self.enter_ix(self.bob, message_id))
        self.assertIn("over", ix.last["content"])
        self.assertEqual((await self.bot.db.get_user(2))["cash"], config.STARTING_CASH)

    async def test_giveaway_message_comes_back_when_it_is_deleted(self):
        await self.call_giveaway("buebs", self.as_alice(), amount=100, duration=30, winners=1)
        row = (await self.bot.db.open_giveaways())[0]
        await self.channel.messages[row["message_id"]].delete()

        self.assertEqual(await self.giveaway_cog._repair_messages(), 1)
        reposted = await self.bot.db.get_giveaway(row["id"])
        self.assertNotEqual(reposted["message_id"], row["message_id"])
        self.assertIn(reposted["message_id"], self.channel.messages)
        self.assertEqual(await self.giveaway_cog._repair_messages(), 0)

    async def test_giveaway_cancel_returns_the_prize_and_stops_the_button(self):
        await self.call_giveaway("buebs", self.as_alice(), amount=100, duration=30, winners=1)
        message_id = self.channel.next_message_id - 1

        ix = await self.call_giveaway("cancel", self.as_bob(), giveaway=1)
        self.assertTrue(ix.denied, "only the host can cancel")
        self.assertEqual((await self.bot.db.get_user(1))["cash"], config.STARTING_CASH - 100)

        ix = await self.call_giveaway("cancel", self.as_alice(), giveaway=1)
        self.assertFalse(ix.denied, ix.last_embed.description)
        self.assertEqual((await self.bot.db.get_user(1))["cash"], config.STARTING_CASH)
        self.assertEqual(await self.bot.db.open_giveaways(), [])
        self.assertIn("cancelled", self.channel.messages[message_id].record["embed"].title)

    async def test_giveaway_cancel_refuses_a_finished_raffle(self):
        await self.call_giveaway("buebs", self.as_alice(), amount=100, duration=30, winners=1)
        message_id = self.channel.next_message_id - 1
        await self.press_enter(self.enter_ix(self.bob, message_id))
        await self.bot.db._execute("UPDATE giveaways SET ends_at = ?", (mechanics.now_ts() - 1,))
        await self.giveaway_cog._draw_due()

        ix = await self.call_giveaway("cancel", self.as_alice(), giveaway=1)
        self.assertTrue(ix.denied)
        self.assertEqual((await self.bot.db.get_user(1))["cash"], config.STARTING_CASH - 100)

    async def test_giveaway_command_reply_is_the_message_the_button_lives_on(self):
        ix = await self.call_giveaway("buebs", self.as_alice(), amount=100, duration=30, winners=1)
        self.assertFalse(ix.denied, ix.last_embed.description)

        reply = ix.sent[0]
        self.assertEqual(reply["kind"], "response")
        self.assertFalse(reply["ephemeral"])
        self.assertIn("Giveaway #1", reply["embed"].title)
        self.assertIsNotNone(reply["view"])

        row = (await self.bot.db.open_giveaways())[0]
        self.assertEqual(row["message_id"], ix.response.original.id)
        self.assertIn(row["message_id"], self.channel.messages)

    async def test_giveaway_winners_announce_as_a_reply_to_the_command_message(self):
        ix = await self.call_giveaway("buebs", self.as_alice(), amount=100, duration=30, winners=1)
        message_id = ix.response.original.id
        await self.press_enter(self.enter_ix(self.bob, message_id))

        await self.bot.db._execute("UPDATE giveaways SET ends_at = ?", (mechanics.now_ts() - 1,))
        self.assertEqual(await self.giveaway_cog._draw_due(), 1)

        announcement = self.channel.sent[-1]
        self.assertIn("Giveaway drawn", announcement["embed"].title)
        self.assertIs(announcement["reference"], self.channel.messages[message_id])

    async def test_giveaway_winners_announce_without_a_reply_when_the_message_is_gone(self):
        ix = await self.call_giveaway("buebs", self.as_alice(), amount=100, duration=30, winners=1)
        message_id = ix.response.original.id
        await self.press_enter(self.enter_ix(self.bob, message_id))
        await self.channel.messages[message_id].delete()

        await self.bot.db._execute("UPDATE giveaways SET ends_at = ?", (mechanics.now_ts() - 1,))
        self.assertEqual(await self.giveaway_cog._draw_due(), 1)

        announcement = self.channel.sent[-1]
        self.assertIn("Giveaway drawn", announcement["embed"].title)
        self.assertIsNone(announcement["reference"])

    async def test_giveaway_gives_the_prize_back_when_the_reply_cannot_post(self):
        ix = self.as_alice()
        ix.response.fail_once = discord.HTTPException(
            SimpleNamespace(status=403, reason="Forbidden"), "Missing Access"
        )

        ix = await self.call_giveaway("buebs", ix, amount=100, duration=10, winners=1)

        self.assertTrue(ix.denied)
        self.assertEqual((await self.bot.db.get_user(1))["cash"], config.STARTING_CASH)
        self.assertEqual(await self.bot.db.open_giveaways(), [])

    async def test_the_currency_is_called_buebs_everywhere(self):
        self.assertEqual(config.CURRENCY, "buebs")
        self.assertEqual(coins(500), f"{config.COIN} 500 buebs")

        ix = FakeInteraction(self.guild, self.alice)
        await botmod.help_command.callback(ix)
        text = ix.last_embed.description + ix.last_embed.footer.text
        text += "".join(f.value for f in ix.last_embed.fields)
        self.assertIn("buebs", text)
        self.assertNotIn("coin", text.replace("buebs", ""))

    # ------------------------------------------------------------------ owner cooldowns

    async def test_owner_reset_cooldowns(self):
        now = mechanics.now_ts()
        await self.bot.db.get_user(1)
        await self.bot.db.update_user(1, last_daily=now, last_work=now, last_fish=now, last_gamble=now)
        ix = await self.call(
            self.owner_cog, "reset_cooldowns", self.as_alice(), user=FakeMember(self.alice)
        )
        self.assertFalse(ix.denied, ix.last_embed.description)
        row = await self.bot.db.get_user(1)
        for key in ("last_daily", "last_work", "last_fish", "last_gamble", "last_crime", "last_rob", "last_heist"):
            self.assertEqual(row[key], 0, key)

    async def test_owner_reset_wipes_fish_state_too(self):
        await self.bot.db.get_user(1)
        await self.bot.db.update_user(1, bait_charges=3, fish_jackpot=1, last_fish=mechanics.now_ts())
        await self.call(self.owner_cog, "reset", self.as_alice(), user=FakeMember(self.alice))
        row = await self.bot.db.get_user(1)
        self.assertEqual((row["last_fish"], row["bait_charges"], row["fish_jackpot"]), (0, 0, 0))

    async def test_hijack_is_owner_only(self):
        command = self.owner_cog.hijack
        self.assertTrue(await command._check_can_run(self.as_alice()))
        with self.assertRaises(app_commands.CheckFailure):
            await command._check_can_run(self.as_bob())

        menu = owner_mod.hijack_reply
        self.assertTrue(await menu._check_can_run(self.as_alice()))
        with self.assertRaises(app_commands.CheckFailure):
            await menu._check_can_run(self.as_bob())

        panel_menu = owner_mod.timeout_member
        self.assertTrue(await panel_menu._check_can_run(self.as_alice()))
        with self.assertRaises(app_commands.CheckFailure):
            await panel_menu._check_can_run(self.as_bob())

    async def test_hijack_is_hidden_from_anyone_without_administrator(self):
        hidden = discord.Permissions(administrator=True)
        self.assertEqual(self.owner_cog.hijack.default_permissions, hidden)
        self.assertEqual(owner_mod.hijack_reply.default_permissions, hidden)
        self.assertEqual(owner_mod.timeout_member.default_permissions, hidden)
        menus = [c for c in self.bot.tree.get_commands() if isinstance(c, app_commands.ContextMenu)]
        self.assertEqual([menu.name for menu in menus], ["Hijack Reply", "Delete Message", "Timeout"])
        self.assertNotIn("/hijack", botmod.HELP_SECTIONS[1][1])

    async def test_hijack_sends_attachment_without_text(self):
        original = config.HIJACK_TYPE_DELAY
        config.HIJACK_TYPE_DELAY = (0.05, 0.05)
        try:
            ix = await self.call(
                self.owner_cog,
                "hijack",
                self.as_alice(),
                attachment=FakeAttachment("cat.png"),
            )
        finally:
            config.HIJACK_TYPE_DELAY = original
        posted = ix.channel.sent[0]
        self.assertIsNone(posted["content"])
        self.assertEqual(posted["file"], "FILE:cat.png")
        self.assertEqual(ix.channel.history, [None])
        self.assertEqual(ix.last["content"], "📨 Message sent")

    async def test_hijack_sends_text_and_attachment_together(self):
        original = config.HIJACK_TYPE_DELAY
        config.HIJACK_TYPE_DELAY = (0, 0)
        try:
            ix = await self.call(
                self.owner_cog,
                "hijack",
                self.as_alice(),
                text="look at this",
                attachment=FakeAttachment("dog.png"),
            )
        finally:
            config.HIJACK_TYPE_DELAY = original
        posted = ix.channel.sent[0]
        self.assertEqual(posted["content"], "look at this")
        self.assertEqual(posted["file"], "FILE:dog.png")
        self.assertEqual(ix.channel.history, ["look at this"])

    async def test_hijack_requires_text_or_attachment(self):
        ix = await self.call(self.owner_cog, "hijack", self.as_alice())
        self.assertTrue(ix.last["ephemeral"])
        self.assertIn("Give some text", ix.last["content"])
        self.assertEqual(ix.channel.sent, [])

    async def test_give_role_adds_the_role_privately(self):
        member = FakeMember(self.bob)
        self.guild.put_member(member)
        role = FakeRole(50, "VIP")

        with self.assertLogs("economy.owner", level="INFO") as captured:
            ix = await self.call(self.owner_cog, "give_role", self.as_alice(), user=self.bob, role=role)

        self.assertTrue(ix.last["ephemeral"])
        self.assertEqual(ix.last["embed"].title, "Role given")
        self.assertEqual(member.roles_added, [role])
        joined = "\n".join(captured.output)
        self.assertIn("allowed=True", joined)
        self.assertIn("<@2>", joined)
        self.assertIn("VIP", joined)
        self.assertIn("message=Gave **VIP** to <@2>.", joined)

    async def test_give_role_denies_non_owners(self):
        member = FakeMember(self.alice)
        self.guild.put_member(member)
        role = FakeRole(50, "VIP")

        with self.assertLogs("economy.owner", level="INFO") as captured:
            ix = await self.call(self.owner_cog, "give_role", self.as_bob(), user=self.alice, role=role)

        self.assertTrue(ix.denied)
        self.assertIn("owner only command", ix.last["embed"].description)
        self.assertEqual(member.roles_added, [])
        joined = "\n".join(captured.output)
        self.assertIn("allowed=False", joined)
        self.assertIn("<@1>", joined)
        self.assertIn("VIP", joined)
        self.assertIn("message=🔒 This is an owner only command.", joined)

    async def test_give_role_can_remove_a_role(self):
        member = FakeMember(self.bob)
        self.guild.put_member(member)
        role = FakeRole(50, "VIP")

        with self.assertLogs("economy.owner", level="INFO") as captured:
            ix = await self.call(
                self.owner_cog,
                "give_role",
                self.as_alice(),
                user=self.bob,
                role=role,
                action="remove",
            )

        self.assertTrue(ix.last["ephemeral"])
        self.assertEqual(ix.last["embed"].title, "Role removed")
        self.assertEqual(member.roles_removed, [role])
        self.assertEqual(member.roles_added, [])
        self.assertIn("action=remove", "\n".join(captured.output))
        self.assertIn("message=Removed **VIP** from <@2>.", "\n".join(captured.output))

    async def test_give_role_works_when_the_member_cache_is_cold(self):
        payload = PayloadMember(self.bob)
        role = FakeRole(50, "VIP")
        self.guild.members = []

        with self.assertLogs("economy.owner", level="INFO") as captured:
            ix = await self.call(self.owner_cog, "give_role", self.as_alice(), user=payload, role=role)

        self.assertFalse(ix.denied)
        self.assertEqual(payload.roles_added, [role])
        self.assertIn("message=Gave **VIP** to <@2>.", "\n".join(captured.output))

    async def test_give_role_fetches_members_the_cache_does_not_have(self):
        role = FakeRole(50, "VIP")
        fetched = FakeMember(self.bob)
        self.guild.members = [fetched]
        self.guild.get_member = lambda user_id: None

        ix = await self.call(self.owner_cog, "give_role", self.as_alice(), user=self.bob, role=role)

        self.assertFalse(ix.denied)
        self.assertEqual(fetched.roles_added, [role])

    async def test_give_role_requires_bot_manage_permissions(self):
        ix = self.as_alice()
        ix.app_permissions = discord.Permissions()
        role = FakeRole(50, "VIP")

        ix = await self.call(self.owner_cog, "give_role", ix, user=self.bob, role=role)

        self.assertTrue(ix.denied)
        self.assertIn("Manage Roles", ix.last["embed"].description)

    async def test_give_role_rejects_users_outside_the_server(self):
        stranger = FakeUser(3, "Eve")
        role = FakeRole(50, "VIP")

        ix = await self.call(self.owner_cog, "give_role", self.as_alice(), user=stranger, role=role)

        self.assertTrue(ix.denied)
        self.assertIn("isn't in this server", ix.last["embed"].description)

    async def test_give_role_reports_role_position_failures(self):
        member = FakeMember(self.bob)
        member.fail_add = True
        self.guild.put_member(member)
        role = FakeRole(50, "VIP")

        with self.assertLogs("economy.owner", level="INFO"):
            ix = await self.call(self.owner_cog, "give_role", self.as_alice(), user=self.bob, role=role)

        self.assertTrue(ix.denied)
        self.assertIn("Couldn't add", ix.last["embed"].description)

    async def test_give_role_is_hidden_from_anyone_without_administrator(self):
        hidden = discord.Permissions(administrator=True)
        self.assertEqual(self.owner_cog.give_role.default_permissions, hidden)
        self.assertNotIn("/give-role", botmod.HELP_SECTIONS[1][1])

    async def test_make_role_creates_the_role_and_reports_it(self):
        self.guild.roles = [FakeRole(0, "@everyone")]
        role_permissions = "manage_roles send_messages"

        with self.assertLogs("economy.owner", level="INFO") as captured:
            ix = await self.call_make_role(
                self.as_alice(),
                "VIP",
                permissions=role_permissions,
                position=None,
            )

        created = self.guild.created_roles[0]
        self.assertFalse(ix.denied)
        self.assertTrue(ix.last["ephemeral"])
        self.assertIn("VIP", ix.last["embed"].description)
        self.assertTrue(created.permissions.manage_roles)
        self.assertTrue(created.permissions.send_messages)
        joined = "\n".join(captured.output)
        self.assertIn("MAKE-ROLE used by <@1>: allowed=True name=VIP", joined)
        self.assertIn("permissions=manage_roles send_messages", joined)
        self.assertIn("message=Created", joined)

    async def test_make_role_can_be_placed_at_the_top(self):
        self.guild.roles = [FakeRole(0, "@everyone"), FakeRole(10, "mod", position=1)]

        ix = await self.call_make_role(self.as_alice(), "Admin", position="top")

        created = self.guild.created_roles[0]
        self.assertFalse(ix.denied)
        self.assertEqual(created.position, 2)
        self.assertFalse(created.permissions.administrator)

    async def test_make_role_places_at_the_bottom_with_one(self):
        self.guild.roles = [FakeRole(0, "@everyone"), FakeRole(10, "top", position=1)]

        with self.assertLogs("economy.owner", level="INFO") as captured:
            ix = await self.call_make_role(self.as_alice(), "Lowly", position="1")

        created = self.guild.created_roles[0]
        self.assertFalse(ix.denied)
        self.assertEqual(created.position, 1)
        self.assertIn("position=1", "\n".join(captured.output))

    async def test_make_role_rejects_unknown_permissions(self):
        self.guild.roles = [FakeRole(0, "@everyone")]

        with self.assertLogs("economy.owner", level="INFO") as captured:
            ix = await self.call_make_role(self.as_alice(), "VIP", permissions="nuke_everything")

        self.assertTrue(ix.denied)
        self.assertIn("Unknown permission", ix.last["embed"].description)
        self.assertEqual(self.guild.created_roles, [])
        self.assertIn("message=Unknown permission", "\n".join(captured.output))

    async def test_make_role_rejects_unknown_positions(self):
        self.guild.roles = [FakeRole(0, "@everyone")]

        ix = await self.call_make_role(self.as_alice(), "VIP", position="middle")

        self.assertTrue(ix.denied)
        self.assertIn("Unknown position", ix.last["embed"].description)
        self.assertEqual(self.guild.created_roles, [])

    async def test_make_role_keeps_the_role_when_the_position_is_out_of_range(self):
        self.guild.roles = [FakeRole(0, "@everyone"), FakeRole(10, "mod", position=1)]

        with self.assertLogs("economy.owner", level="INFO") as captured:
            ix = await self.call_make_role(self.as_alice(), "VIP", position="99")

        created = self.guild.created_roles[0]
        self.assertFalse(ix.denied)
        self.assertEqual(ix.last["embed"].title, "Role created")
        self.assertIn("out of range", ix.last["embed"].description)
        self.assertEqual(created.position, 2)
        self.assertIn("out of range", "\n".join(captured.output))

    async def test_make_role_denies_non_owners(self):
        with self.assertLogs("economy.owner", level="INFO") as captured:
            ix = await self.call_make_role(self.as_bob(), "VIP")

        self.assertTrue(ix.denied)
        self.assertIn("owner only command", ix.last["embed"].description)
        joined = "\n".join(captured.output)
        self.assertIn("allowed=False", joined)
        self.assertIn("message=🔒 This is an owner only command.", joined)

    async def test_make_role_requires_bot_manage_permissions(self):
        ix = self.as_alice()
        ix.app_permissions = discord.Permissions()
        self.guild.roles = [FakeRole(0, "@everyone")]

        ix = await self.call_make_role(ix, "VIP")

        self.assertTrue(ix.denied)
        self.assertIn("Manage Roles", ix.last["embed"].description)

    async def test_make_role_needs_a_server(self):
        ix = await self.call_make_role(self.as_dm(), "VIP")

        self.assertTrue(ix.denied)
        self.assertIn("inside a server", ix.last["embed"].description)

    async def test_make_role_reports_creation_failures(self):
        self.guild.roles = [FakeRole(0, "@everyone")]
        self.guild.fail_create = True

        with self.assertLogs("economy.owner", level="INFO") as captured:
            ix = await self.call_make_role(self.as_alice(), "VIP")

        self.assertTrue(ix.denied)
        self.assertIn("couldn't create", ix.last["embed"].description)
        self.assertIn("message=I couldn't create that role.", "\n".join(captured.output))

    async def test_make_role_keeps_the_role_when_the_move_fails(self):
        self.guild.roles = [FakeRole(0, "@everyone"), FakeRole(10, "mod", position=1)]
        self.guild.fail_edit_next = True

        with self.assertLogs("economy.owner", level="INFO") as captured:
            ix = await self.call_make_role(self.as_alice(), "VIP", position="top")

        self.assertFalse(ix.denied)
        self.assertIn("couldn't move it", ix.last["embed"].description)
        self.assertEqual(len(self.guild.created_roles), 1)
        self.assertIn("message=Created", "\n".join(captured.output))

    async def test_move_role_moves_it_and_reports_it(self):
        role = FakeRole(50, "VIP", position=3)
        self.guild.roles = [FakeRole(0, "@everyone"), role, FakeRole(10, "mod", position=1)]

        with self.assertLogs("economy.owner", level="INFO") as captured:
            ix = await self.call(self.owner_cog, "move_role", self.as_alice(), role=role, position="top")

        self.assertFalse(ix.denied)
        self.assertTrue(ix.last["ephemeral"])
        self.assertEqual(role.position, 2)
        joined = "\n".join(captured.output)
        self.assertIn("MOVE-ROLE used by <@1>: allowed=True role=VIP", joined)
        self.assertIn("message=Moved **VIP** to position 2.", joined)

    async def test_move_role_reports_when_nothing_needs_to_change(self):
        role = FakeRole(50, "VIP", position=1)
        self.guild.roles = [FakeRole(0, "@everyone"), role]

        ix = await self.call(self.owner_cog, "move_role", self.as_alice(), role=role, position="1")

        self.assertFalse(ix.denied)
        self.assertEqual(ix.last["embed"].title, "No move needed")
        self.assertEqual(role.position, 1)

    async def test_move_role_rejects_everyone(self):
        everyone = FakeRole(0, "@everyone", position=0)
        self.guild.roles = [everyone]

        ix = await self.call(self.owner_cog, "move_role", self.as_alice(), role=everyone, position="top")

        self.assertTrue(ix.denied)
        self.assertIn("@everyone", ix.last["embed"].description)

    async def test_move_role_rejects_unknown_positions(self):
        role = FakeRole(50, "VIP", position=1)
        self.guild.roles = [FakeRole(0, "@everyone"), role]

        ix = await self.call(self.owner_cog, "move_role", self.as_alice(), role=role, position="somewhere")

        self.assertTrue(ix.denied)
        self.assertIn("Unknown position", ix.last["embed"].description)
        self.assertEqual(role.position, 1)

    async def test_move_role_denies_non_owners(self):
        role = FakeRole(50, "VIP", position=1)
        self.guild.roles = [FakeRole(0, "@everyone"), role]

        with self.assertLogs("economy.owner", level="INFO") as captured:
            ix = await self.call(self.owner_cog, "move_role", self.as_bob(), role=role, position="top")

        self.assertTrue(ix.denied)
        self.assertEqual(role.position, 1)
        self.assertIn("allowed=False", "\n".join(captured.output))

    async def test_move_role_reports_move_failures(self):
        role = FakeRole(50, "VIP", position=1)
        role.fail_edit = True
        self.guild.roles = [FakeRole(0, "@everyone"), FakeRole(10, "mod", position=1), role]

        with self.assertLogs("economy.owner", level="INFO") as captured:
            ix = await self.call(self.owner_cog, "move_role", self.as_alice(), role=role, position="top")

        self.assertTrue(ix.denied)
        self.assertIn("Couldn't move", ix.last["embed"].description)
        self.assertIn("message=Couldn't move **VIP** there", "\n".join(captured.output))

    async def test_delete_role_deletes_it_and_reports_it(self):
        role = FakeRole(50, "VIP")
        self.guild.roles = [FakeRole(0, "@everyone"), role]

        with self.assertLogs("economy.owner", level="INFO") as captured:
            ix = await self.call(self.owner_cog, "delete_role", self.as_alice(), role=role)

        self.assertFalse(ix.denied)
        self.assertTrue(ix.last["ephemeral"])
        self.assertTrue(role.deleted)
        joined = "\n".join(captured.output)
        self.assertIn("DELETE-ROLE used by <@1>: allowed=True role=VIP", joined)
        self.assertIn("message=Deleted **VIP**.", joined)

    async def test_delete_role_rejects_everyone(self):
        everyone = FakeRole(0, "@everyone", position=0)
        self.guild.roles = [everyone]

        ix = await self.call(self.owner_cog, "delete_role", self.as_alice(), role=everyone)

        self.assertTrue(ix.denied)
        self.assertIn("@everyone", ix.last["embed"].description)
        self.assertFalse(everyone.deleted)

    async def test_delete_role_rejects_managed_roles(self):
        role = FakeRole(50, "booster role", managed=True)
        self.guild.roles = [FakeRole(0, "@everyone"), role]

        ix = await self.call(self.owner_cog, "delete_role", self.as_alice(), role=role)

        self.assertTrue(ix.denied)
        self.assertIn("Discord manages", ix.last["embed"].description)
        self.assertFalse(role.deleted)

    async def test_delete_role_denies_non_owners(self):
        role = FakeRole(50, "VIP")
        self.guild.roles = [FakeRole(0, "@everyone"), role]

        with self.assertLogs("economy.owner", level="INFO") as captured:
            ix = await self.call(self.owner_cog, "delete_role", self.as_bob(), role=role)

        self.assertTrue(ix.denied)
        self.assertIn("owner only command", ix.last["embed"].description)
        self.assertFalse(role.deleted)
        self.assertIn("allowed=False", "\n".join(captured.output))

    async def test_delete_role_requires_bot_manage_permissions(self):
        role = FakeRole(50, "VIP")
        self.guild.roles = [FakeRole(0, "@everyone"), role]
        ix = self.as_alice()
        ix.app_permissions = discord.Permissions()

        ix = await self.call(self.owner_cog, "delete_role", ix, role=role)

        self.assertTrue(ix.denied)
        self.assertIn("Manage Roles", ix.last["embed"].description)
        self.assertFalse(role.deleted)

    async def test_delete_role_reports_delete_failures(self):
        role = FakeRole(50, "VIP")
        role.fail_delete = True
        self.guild.roles = [FakeRole(0, "@everyone"), role]

        with self.assertLogs("economy.owner", level="INFO") as captured:
            ix = await self.call(self.owner_cog, "delete_role", self.as_alice(), role=role)

        self.assertTrue(ix.denied)
        self.assertIn("Couldn't delete", ix.last["embed"].description)
        self.assertIn("message=Couldn't delete **VIP**", "\n".join(captured.output))

    async def test_role_commands_send_no_audit_log_reason(self):
        self.guild.roles = [FakeRole(0, "@everyone"), FakeRole(10, "mod", position=1)]
        member = FakeMember(self.bob)
        self.guild.put_member(member)
        role = FakeRole(50, "VIP", position=1)

        await self.call(self.owner_cog, "give_role", self.as_alice(), user=self.bob, role=role)
        await self.call(
            self.owner_cog,
            "give_role",
            self.as_alice(),
            user=self.bob,
            role=role,
            action="remove",
        )
        await self.call_make_role(self.as_alice(), "Fresh", permissions=None, position="top")
        await self.call(self.owner_cog, "move_role", self.as_alice(), role=role, position="top")
        panel = self.open_editor(role)
        await panel.toggle_permission("manage_roles", self.as_alice())
        await self.last_page(panel, self.as_alice())
        await self.option_button(panel, "mentionable").callback(self.as_alice())
        await self.call(self.owner_cog, "delete_role", self.as_alice(), role=role)

        created = self.guild.created_roles[0]
        self.assertIsNone(member.add_reason, "no audit-log reason should be sent")
        self.assertIsNone(member.remove_reason, "no audit-log reason should be sent")
        self.assertIsNone(getattr(created, "edit_reason", None), "no audit-log reason should be sent")
        self.assertIsNone(self.guild.create_reason, "no audit-log reason should be sent")
        self.assertIsNone(self.guild.position_reason, "no audit-log reason should be sent")
        self.assertIsNone(role.edit_reason, "no audit-log reason should be sent")
        self.assertIsNone(role.delete_reason, "no audit-log reason should be sent")

    async def test_role_commands_are_hidden_from_anyone_without_administrator(self):
        hidden = discord.Permissions(administrator=True)
        for name in ("make_role", "move_role", "delete_role"):
            self.assertEqual(getattr(self.owner_cog, name).default_permissions, hidden)
        help_text = "\n".join(body for _, body in botmod.HELP_SECTIONS)
        for name in ("/make-role", "/move-role", "/delete-role"):
            self.assertNotIn(name, help_text)

    # ------------------------------------------------------------ edit-role

    @property
    def owner_module(self):
        """The owner module the bot really runs - load_extension re-imports a fresh copy."""
        return sys.modules[self.owner_cog.__class__.__module__]

    def open_editor(self, role=None, *, owner_id: int = 1, grantable=None):
        role = role if role is not None else FakeRole(50, "VIP")
        if grantable is None:
            grantable = discord.Permissions.all()
        editor = self.owner_module.RolePermissionEditor
        return editor(role=role, owner_id=owner_id, grantable=grantable)

    def permission_button(self, view, flag: str):
        return next(item for item in view.children if getattr(item, "flag", None) == flag)

    def option_button(self, view, option: str):
        return next(item for item in view.children if getattr(item, "option", None) == option)

    async def last_page(self, panel, ix) -> None:
        while panel.page < panel.page_count - 1:
            await self.page_button(panel, 1).callback(ix)

    def page_button(self, view, delta: int):
        return next(
            item
            for item in view.children
            if isinstance(item, self.owner_module.PageButton) and item.delta == delta
        )

    async def test_edit_role_opens_a_private_button_panel(self):
        role = FakeRole(50, "VIP")
        self.guild.roles = [FakeRole(0, "@everyone"), role]

        with self.assertLogs("economy.owner", level="INFO") as captured:
            ix = await self.call(self.owner_cog, "edit_role", self.as_alice(), role=role)

        self.assertFalse(ix.denied)
        self.assertTrue(ix.last["ephemeral"])
        panel = ix.last["view"]
        self.assertIsInstance(panel, self.owner_module.RolePermissionEditor)
        self.assertEqual(panel.owner_id, self.alice.id)
        self.assertIsNotNone(panel.message)
        self.assertIn("Now editing **VIP**", ix.last["embed"].description)
        self.assertIn("Page 1 of", ix.last["embed"].footer.text)
        self.assertIn("EDIT-ROLE used by <@1>: allowed=True role=VIP", "\n".join(captured.output))

    async def test_edit_role_is_owner_only(self):
        with self.assertLogs("economy.owner", level="INFO") as captured:
            ix = await self.call(self.owner_cog, "edit_role", self.as_bob(), role=FakeRole(50, "VIP"))

        self.assertTrue(ix.denied)
        joined = "\n".join(captured.output)
        self.assertIn("allowed=False", joined)
        self.assertIn("message=🔒 This is an owner only command.", joined)

    async def test_edit_role_needs_a_server(self):
        ix = await self.call(self.owner_cog, "edit_role", self.as_dm(), role=FakeRole(50, "VIP"))

        self.assertTrue(ix.denied)
        self.assertIn("inside a server", ix.last["embed"].description)

    async def test_edit_role_requires_bot_manage_permissions(self):
        ix = self.as_alice()
        ix.app_permissions = discord.Permissions()

        ix = await self.call(self.owner_cog, "edit_role", ix, role=FakeRole(50, "VIP"))

        self.assertTrue(ix.denied)
        self.assertIn("Manage Roles", ix.last["embed"].description)

    async def test_edit_role_rejects_everyone(self):
        everyone = FakeRole(0, "@everyone", position=0)

        ix = await self.call(self.owner_cog, "edit_role", self.as_alice(), role=everyone)

        self.assertTrue(ix.denied)
        self.assertIn("@everyone", ix.last["embed"].description)

    async def test_edit_role_rejects_managed_roles(self):
        role = FakeRole(50, "booster role", managed=True)

        ix = await self.call(self.owner_cog, "edit_role", self.as_alice(), role=role)

        self.assertTrue(ix.denied)
        self.assertIn("Discord manages", ix.last["embed"].description)

    async def test_edit_role_rejects_roles_above_the_bot(self):
        role = FakeRole(50, "VIP", position=60)
        self.guild.me.top_role.position = 50

        ix = await self.call(self.owner_cog, "edit_role", self.as_alice(), role=role)

        self.assertTrue(ix.denied)
        self.assertIn("top role has to sit above it", ix.last["embed"].description)

    async def test_edit_role_is_hidden_from_anyone_without_administrator(self):
        self.assertEqual(self.owner_cog.edit_role.default_permissions, discord.Permissions(administrator=True))
        help_text = "\n".join(body for _, body in botmod.HELP_SECTIONS)
        self.assertNotIn("/edit-role", help_text)

    def test_permission_list_covers_every_permission_once(self):
        names = self.owner_module.ROLE_PERMISSIONS
        flags = [discord.Permissions.VALID_FLAGS[name] for name in names]
        self.assertEqual(set(flags), set(discord.Permissions.VALID_FLAGS.values()))
        self.assertEqual(len(flags), len(set(flags)))

    def test_bot_grantable_permissions_expand_administrator(self):
        self.assertTrue(self.owner_module.bot_grantable_permissions(self.guild).ban_members)

        self.guild.me.guild_permissions = discord.Permissions(manage_guild=True)
        grantable = self.owner_module.bot_grantable_permissions(self.guild)

        self.assertTrue(grantable.manage_guild)
        self.assertFalse(grantable.ban_members)

    async def test_permission_buttons_show_granted_missing_and_locked(self):
        role = FakeRole(50, "VIP")
        role.permissions = discord.Permissions(connect=True, manage_guild=True)
        panel = self.open_editor(role, grantable=discord.Permissions(connect=True, ban_members=True))

        self.assertEqual(len(panel.children), self.owner_module.PERMISSIONS_PER_PAGE + 2)

        editable = self.permission_button(panel, "connect")
        self.assertEqual(editable.style, discord.ButtonStyle.success)
        self.assertFalse(editable.disabled)

        missing = self.permission_button(panel, "ban_members")
        self.assertEqual(missing.style, discord.ButtonStyle.danger)
        self.assertFalse(missing.disabled)

        locked = self.permission_button(panel, "manage_guild")
        self.assertEqual(locked.style, discord.ButtonStyle.secondary)
        self.assertTrue(locked.disabled)
        self.assertTrue(locked.label.endswith(" ✓"))

    async def test_permission_buttons_toggle_the_role(self):
        role = FakeRole(50, "VIP")
        panel = self.open_editor(role)
        ix = self.as_alice()

        await self.permission_button(panel, "ban_members").callback(ix)

        self.assertTrue(role.permissions.ban_members)
        self.assertTrue(panel.flags.ban_members)
        self.assertEqual(ix.last["kind"], "response.edit")
        self.assertIn("Page 1 of", ix.last["embed"].footer.text)
        self.assertEqual(self.permission_button(panel, "ban_members").style, discord.ButtonStyle.success)

        await self.permission_button(panel, "ban_members").callback(ix)

        self.assertFalse(role.permissions.ban_members)
        self.assertFalse(panel.flags.ban_members)
        self.assertEqual(self.permission_button(panel, "ban_members").style, discord.ButtonStyle.danger)

    async def test_permission_buttons_roll_back_when_discord_refuses(self):
        role = FakeRole(50, "VIP")
        role.fail_edit = True
        panel = self.open_editor(role)
        ix = self.as_alice()

        await self.permission_button(panel, "ban_members").callback(ix)

        self.assertFalse(panel.flags.ban_members)
        self.assertFalse(role.permissions.ban_members)
        self.assertIn("Couldn't update", ix.last["embed"].description)
        self.assertEqual(self.permission_button(panel, "ban_members").style, discord.ButtonStyle.danger)

    async def test_paging_buttons_step_through_the_permissions(self):
        panel = self.open_editor()
        ix = self.as_alice()
        self.assertEqual(panel.page_count, 3)

        self.assertTrue(self.page_button(panel, -1).disabled)
        self.assertEqual(self.page_button(panel, -1).style, discord.ButtonStyle.secondary)
        self.assertFalse(self.page_button(panel, 1).disabled)
        self.assertEqual(self.page_button(panel, 1).style, discord.ButtonStyle.success)

        await self.page_button(panel, 1).callback(ix)

        self.assertEqual(panel.page, 1)
        self.assertFalse(self.page_button(panel, -1).disabled)
        self.assertEqual(ix.last["kind"], "response.edit")
        self.assertIn("Page 2 of 3", ix.last["embed"].footer.text)

        await self.page_button(panel, 1).callback(ix)
        await self.page_button(panel, 1).callback(ix)

        self.assertEqual(panel.page, 2)
        self.assertTrue(self.page_button(panel, 1).disabled)
        self.assertIn("Page 3 of 3", ix.last["embed"].footer.text)
        shown = [item for item in panel.children if isinstance(item, self.owner_module.PermissionButton)]
        total = len(self.owner_module.ROLE_PERMISSIONS)
        self.assertEqual(len(shown), total - 2 * self.owner_module.PERMISSIONS_PER_PAGE)

    async def test_the_last_page_offers_the_role_toggles(self):
        panel = self.open_editor()
        ix = self.as_alice()

        self.assertEqual(
            [
                item.option
                for item in panel.children
                if isinstance(item, self.owner_module.RoleOptionButton)
            ],
            [],
        )

        await self.last_page(panel, ix)

        toggles = [
            item for item in panel.children if isinstance(item, self.owner_module.RoleOptionButton)
        ]
        self.assertEqual([item.option for item in toggles], ["mentionable", "hoist"])
        self.assertEqual(
            [item.label for item in toggles],
            [text for _option, text in self.owner_module.ROLE_OPTIONS],
        )
        self.assertEqual({item.row for item in toggles}, {self.owner_module.NAV_ROW - 1})
        self.assertEqual(toggles[0].style, discord.ButtonStyle.danger)
        self.assertIn("Page 3 of 3", ix.last["embed"].footer.text)

    async def test_the_role_toggles_edit_mentionable_and_hoist(self):
        role = FakeRole(50, "VIP")
        panel = self.open_editor(role)
        ix = self.as_alice()
        await self.last_page(panel, ix)

        await self.option_button(panel, "mentionable").callback(ix)

        self.assertTrue(role.mentionable)
        self.assertTrue(panel.options["mentionable"])
        self.assertEqual(ix.last["kind"], "response.edit")
        self.assertEqual(self.option_button(panel, "mentionable").style, discord.ButtonStyle.success)
        self.assertIsNone(panel.error)

        await self.option_button(panel, "hoist").callback(ix)

        self.assertTrue(role.hoist)
        self.assertTrue(panel.options["hoist"])
        self.assertEqual(self.option_button(panel, "hoist").style, discord.ButtonStyle.success)

    async def test_a_role_toggle_rolls_back_when_discord_refuses(self):
        role = FakeRole(50, "VIP")
        role.fail_edit = True
        panel = self.open_editor(role)
        ix = self.as_alice()
        await self.last_page(panel, ix)

        await self.option_button(panel, "mentionable").callback(ix)

        self.assertFalse(role.mentionable)
        self.assertFalse(panel.options["mentionable"])
        self.assertIn("Couldn't update", ix.last["embed"].description)
        self.assertIn("Allow everyone to mention this role", ix.last["embed"].description)
        self.assertEqual(self.option_button(panel, "mentionable").style, discord.ButtonStyle.danger)

    async def test_role_toggles_start_from_what_the_role_already_is(self):
        role = FakeRole(50, "VIP")
        role.mentionable = True
        role.hoist = True

        panel = self.open_editor(role)
        await self.last_page(panel, self.as_alice())

        self.assertEqual(self.option_button(panel, "mentionable").style, discord.ButtonStyle.success)
        self.assertEqual(self.option_button(panel, "hoist").style, discord.ButtonStyle.success)

    async def test_editor_ignores_anyone_else(self):
        panel = self.open_editor()
        ix = self.as_bob()

        self.assertFalse(await panel.interaction_check(ix))
        self.assertEqual(ix.last["content"], "Only the person who ran `/edit-role` can use these buttons.")
        self.assertTrue(ix.last["ephemeral"])
        self.assertTrue(await panel.interaction_check(self.as_alice()))

    async def test_editor_disables_every_button_when_it_times_out(self):
        panel = self.open_editor()
        panel.message = FakeMessage([])

        await panel.on_timeout()

        self.assertTrue(all(item.disabled for item in panel.children))
        self.assertEqual(panel.message.sink[0]["view"], panel)

    async def test_editor_survives_a_message_discord_already_deleted(self):
        class Gone:
            async def edit(self, **kwargs):
                raise discord.HTTPException(SimpleNamespace(status=404, reason="Unknown Message"), "gone")

        panel = self.open_editor()
        panel.message = Gone()

        await panel.on_timeout()

        self.assertTrue(all(item.disabled for item in panel.children))

    # --------------------------------------------------------- edit-channel

    def open_channel_editor(self, *, owner_id: int = 1, grantable=None):
        return self.owner_module.ChannelPermissionEditor(
            guild=self.guild,
            owner_id=owner_id,
            grantable=discord.Permissions.all() if grantable is None else grantable,
        )

    def channel_button(self, panel, name: str):
        return next(
            item
            for item in panel.children
            if isinstance(item, self.owner_module.ChannelButton) and item.channel.name == name
        )

    def tab_button(self, panel, tab: str):
        return next(
            item
            for item in panel.children
            if isinstance(item, self.owner_module.TabButton) and item.tab == tab
        )

    def user_select(self, panel):
        return next(
            item
            for item in panel.children
            if isinstance(item, self.owner_module.ChannelUserSelect)
        )

    def target_button(self, panel, label: str):
        return next(
            item
            for item in panel.children
            if isinstance(item, self.owner_module.TargetToggleButton) and item.label == label
        )

    def labeled_button(self, panel, label: str):
        return next(item for item in panel.children if getattr(item, "label", None) == label)

    async def to_grid(self, panel, *channels, roles=(), users=()):
        """Drive channel -> next -> targets -> confirm so a test starts at the permission grid."""
        for channel in channels:
            await self.channel_button(panel, channel.name).callback(self.as_alice())
        await self.labeled_button(panel, "Next").callback(self.as_alice())
        for role in roles:
            await self.target_button(panel, role.name).callback(self.as_alice())
        if users:
            await self.tab_button(panel, "users").callback(self.as_alice())
            select = self.user_select(panel)
            select._values = list(users)
            await select.callback(self.as_alice())
        await self.labeled_button(panel, "Confirm").callback(self.as_alice())
        return panel

    async def test_edit_channel_opens_the_wizard_privately(self):
        with self.assertLogs("economy.owner", level="INFO") as captured:
            ix = await self.call(self.owner_cog, "edit_channel", self.as_alice())

        self.assertFalse(ix.denied)
        self.assertTrue(ix.last["ephemeral"])
        panel = ix.last["view"]
        self.assertIsInstance(panel, self.owner_module.ChannelPermissionEditor)
        self.assertEqual(panel.owner_id, self.alice.id)
        self.assertIsNotNone(panel.message)
        self.assertIn("What channel would you like to edit?", ix.last["embed"].description)
        joined = "\n".join(captured.output)
        self.assertIn("EDIT-CHANNEL used by <@1>: allowed=True", joined)
        self.assertIn("message=Opened the channel permission panel.", joined)

    async def test_edit_channel_is_owner_only(self):
        with self.assertLogs("economy.owner", level="INFO") as captured:
            ix = await self.call(self.owner_cog, "edit_channel", self.as_bob())

        self.assertTrue(ix.denied)
        joined = "\n".join(captured.output)
        self.assertIn("allowed=False", joined)
        self.assertIn("message=🔒 This is an owner only command.", joined)

    async def test_edit_channel_needs_a_server(self):
        ix = await self.call(self.owner_cog, "edit_channel", self.as_dm())

        self.assertTrue(ix.denied)
        self.assertIn("inside a server", ix.last["embed"].description)

    async def test_edit_channel_requires_bot_manage_permissions(self):
        ix = self.as_alice()
        ix.app_permissions = discord.Permissions()

        ix = await self.call(self.owner_cog, "edit_channel", ix)

        self.assertTrue(ix.denied)
        self.assertIn("Manage Roles", ix.last["embed"].description)

    async def test_edit_channel_is_hidden_from_anyone_without_administrator(self):
        self.assertEqual(
            self.owner_cog.edit_channel.default_permissions, discord.Permissions(administrator=True)
        )
        help_text = "\n".join(body for _, body in botmod.HELP_SECTIONS)
        self.assertNotIn("/edit-channel", help_text)

    async def test_the_wizard_walks_from_channel_to_targets_to_grid(self):
        channel = FakeChannel(42, "general")
        self.guild.channels = [channel]
        role = FakeRole(50, "VIP")
        self.guild.roles = [FakeRole(0, "@everyone"), role]

        panel = await self.to_grid(self.open_channel_editor(), channel, roles=[role])

        self.assertEqual(panel.stage, "grid")
        self.assertIs(panel.channel, channel)
        self.assertEqual(panel.targets, [role])
        embed = panel.build_embed()
        self.assertIn("What do you want to allow <@&50> to do in **#general**?", embed.description)
        self.assertIn(
            "🟢 granted · 🔴 not granted (✗ denied · no mark inherited) · ⬜ I can't change these",
            embed.description,
        )
        self.assertIn("Page 1 of 2", embed.footer.text)

    async def test_step_one_pages_through_the_channels_the_bot_can_see(self):
        self.guild.channels = [FakeChannel(index, f"channel-{index}") for index in range(25)]
        panel = self.open_channel_editor()
        ix = self.as_alice()

        def buttons():
            return [
                item
                for item in panel.children
                if isinstance(item, self.owner_module.ChannelButton)
            ]

        self.assertEqual(len(buttons()), self.owner_module.PERMISSIONS_PER_PAGE)
        self.assertEqual(panel.page_count, 2)
        self.assertIn("Page 1 of 2 · 25 channels", panel.build_embed().footer.text)
        self.assertTrue(self.page_button(panel, -1).disabled)

        await self.page_button(panel, 1).callback(ix)

        self.assertEqual(panel.page, 1)
        self.assertEqual(len(buttons()), 5)

        await self.channel_button(panel, "channel-7").callback(ix)
        await self.labeled_button(panel, "Next").callback(ix)

        self.assertEqual(panel.stage, "targets")
        channel7 = panel.channel
        self.assertEqual(channel7.name, "channel-7")

        await self.labeled_button(panel, "Change channel").callback(ix)

        self.assertEqual(panel.stage, "channel")
        self.assertEqual(panel.picked_channels, [channel7], "the queue survives going back")

        await self.page_button(panel, 1).callback(ix)
        self.assertEqual(
            self.channel_button(panel, "channel-7").style, discord.ButtonStyle.success
        )

        await self.channel_button(panel, "channel-7").callback(ix)

        self.assertEqual(panel.picked_channels, [], "clicking it again unqueues it")
        self.assertEqual(
            self.channel_button(panel, "channel-7").style, discord.ButtonStyle.secondary
        )
        await self.labeled_button(panel, "Next").callback(ix)

        self.assertEqual(panel.stage, "channel", "Next refuses an empty selection")
        self.assertIn("Pick at least one channel first.", panel.build_embed().description)

    async def test_step_one_orders_channels_the_way_discord_does(self):
        general = FakeChannel(1, "general")
        category = FakeChannel(2, "Info")
        category.type = discord.ChannelType.category
        rules = FakeChannel(3, "rules")
        rules.category_id = category.id
        self.guild.channels = [rules, general, category]

        panel = self.open_channel_editor()

        shown = [
            item.channel.name
            for item in panel.children
            if isinstance(item, self.owner_module.ChannelButton)
        ]
        self.assertEqual(shown, ["general", "Info", "rules"])

    async def test_step_two_switches_tabs_and_queues_roles_and_users(self):
        channel = FakeChannel(42, "general")
        self.guild.channels = [channel]
        role = FakeRole(50, "VIP")
        self.guild.roles = [FakeRole(0, "@everyone"), role]
        member = FakeMember(self.bob)
        self.guild.members = [member]

        panel = self.open_channel_editor()
        ix = self.as_alice()
        await self.channel_button(panel, "general").callback(ix)
        await self.labeled_button(panel, "Next").callback(ix)

        tabs = [
            item for item in panel.children if isinstance(item, self.owner_module.TabButton)
        ]
        self.assertEqual([item.tab for item in tabs], ["roles", "users"])
        self.assertEqual(self.tab_button(panel, "roles").style, discord.ButtonStyle.primary)

        await self.target_button(panel, "VIP").callback(ix)

        self.assertEqual(panel.picked_roles, [role])
        self.assertEqual(self.target_button(panel, "VIP").style, discord.ButtonStyle.success)

        await self.tab_button(panel, "users").callback(ix)

        self.assertEqual(panel.tab, "users")
        self.assertEqual(self.tab_button(panel, "users").style, discord.ButtonStyle.primary)
        select = self.user_select(panel)
        select._values = [member]
        await select.callback(ix)

        self.assertEqual(panel.picked_users, [member])
        self.assertEqual(
            self.target_button(panel, member.display_name).style, discord.ButtonStyle.success
        )

        await self.target_button(panel, member.display_name).callback(ix)
        self.assertEqual(panel.picked_users, [])

        select = self.user_select(panel)
        select._values = [member]
        await select.callback(ix)
        await self.labeled_button(panel, "Confirm").callback(ix)

        self.assertEqual(panel.stage, "grid")
        self.assertEqual(panel.targets, [role, member])

    async def test_the_users_tab_searches_discord_instead_of_the_member_cache(self):
        channel = FakeChannel(42, "general")
        self.guild.channels = [channel]
        self.guild.roles = [FakeRole(0, "@everyone")]
        self.guild.members = []

        panel = self.open_channel_editor()
        ix = self.as_alice()
        await self.channel_button(panel, "general").callback(ix)
        await self.labeled_button(panel, "Next").callback(ix)
        await self.tab_button(panel, "users").callback(ix)

        strangers = [FakeMember(FakeUser(7, "Zoe")), FakeMember(FakeUser(8, "Kai"))]
        select = self.user_select(panel)
        select._values = strangers
        await select.callback(ix)

        self.assertEqual(panel.picked_users, strangers)
        self.assertEqual(
            [
                item.target
                for item in panel.children
                if isinstance(item, self.owner_module.TargetToggleButton)
            ],
            strangers,
        )
        self.assertIn(
            "Use the search box to queue anyone in the server",
            panel.build_embed().description,
        )

        await self.labeled_button(panel, "Confirm").callback(ix)

        self.assertEqual(panel.stage, "grid")
        self.assertEqual(panel.targets, strangers)

    async def test_the_grid_cycles_allow_deny_and_inherit_before_touching_discord(self):
        channel = FakeChannel(42, "general")
        self.guild.channels = [channel]
        role = FakeRole(50, "VIP")
        self.guild.roles = [FakeRole(0, "@everyone"), role]
        panel = await self.to_grid(self.open_channel_editor(), channel, roles=[role])

        button = self.permission_button(panel, "add_reactions")
        self.assertEqual(button.style, discord.ButtonStyle.danger)
        self.assertEqual(button.label, "Add Reactions")

        await button.callback(self.as_alice())
        self.assertIs(panel.rules["add_reactions"], True)
        button = self.permission_button(panel, "add_reactions")
        self.assertEqual(button.style, discord.ButtonStyle.success)
        self.assertEqual(button.label, "Add Reactions ✓")

        await button.callback(self.as_alice())
        self.assertIs(panel.rules["add_reactions"], False)
        button = self.permission_button(panel, "add_reactions")
        self.assertEqual(button.style, discord.ButtonStyle.danger)
        self.assertEqual(button.label, "Add Reactions ✗")

        await button.callback(self.as_alice())
        self.assertIsNone(panel.rules["add_reactions"])
        self.assertEqual(self.permission_button(panel, "add_reactions").label, "Add Reactions")
        self.assertEqual(panel.stage, "grid")
        self.assertEqual(channel.permission_calls, [])

    async def test_the_grid_only_offers_channel_permissions(self):
        channel = FakeChannel(42, "general")
        self.guild.channels = [channel]
        role = FakeRole(50, "VIP")
        self.guild.roles = [FakeRole(0, "@everyone"), role]
        names = self.owner_module.CHANNEL_PERMISSIONS

        self.assertEqual(len(names), len(set(names)))
        for flag in names:
            overwrite = discord.PermissionOverwrite()
            setattr(overwrite, flag, True)
        for guild_only in (
            "administrator",
            "ban_members",
            "change_nickname",
            "kick_members",
            "manage_guild",
            "moderate_members",
            "view_audit_log",
            "view_guild_insights",
        ):
            self.assertNotIn(guild_only, names)
        self.assertIn("send_messages", names)
        self.assertIn("view_channel", names)

        panel = await self.to_grid(self.open_channel_editor(), channel, roles=[role])

        self.assertEqual(panel.page_count, 2)
        flags = [
            item.flag
            for item in panel.children
            if isinstance(item, self.owner_module.ChannelPermissionButton)
        ]
        self.assertEqual(flags, list(names[: self.owner_module.PERMISSIONS_PER_PAGE]))

    async def test_locked_grid_buttons_stay_white_and_explain_themselves(self):
        channel = FakeChannel(42, "general")
        self.guild.channels = [channel]
        role = FakeRole(50, "VIP")
        self.guild.roles = [FakeRole(0, "@everyone"), role]
        granted = discord.PermissionOverwrite()
        granted.add_reactions = True
        channel.overwrites[role.id] = granted
        grantable = discord.Permissions(view_channel=True)

        panel = await self.to_grid(
            self.open_channel_editor(grantable=grantable), channel, roles=[role]
        )
        ix = self.as_alice()

        granted_button = self.permission_button(panel, "add_reactions")
        self.assertEqual(granted_button.style, discord.ButtonStyle.secondary)
        self.assertFalse(granted_button.disabled)
        self.assertEqual(granted_button.label, "Add Reactions ✓")

        locked = self.permission_button(panel, "connect")
        self.assertEqual(locked.style, discord.ButtonStyle.secondary)
        self.assertFalse(locked.disabled)
        self.assertEqual(locked.label, "Connect")

        await locked.callback(ix)

        self.assertIn("I can't change **Connect**", panel.build_embed().description)
        self.assertIsNone(panel.rules["connect"])
        self.assertEqual(channel.permission_calls, [])

    async def test_confirm_refuses_when_nothing_is_queued(self):
        channel = FakeChannel(42, "general")
        self.guild.channels = [channel]
        panel = self.open_channel_editor()

        await self.channel_button(panel, "general").callback(self.as_alice())
        await self.labeled_button(panel, "Next").callback(self.as_alice())
        await self.labeled_button(panel, "Confirm").callback(self.as_alice())

        self.assertEqual(panel.stage, "targets")
        self.assertIn("Pick at least one role or user first.", panel.build_embed().description)

    async def test_confirm_refuses_roles_above_the_bot(self):
        channel = FakeChannel(42, "general")
        self.guild.channels = [channel]
        role = FakeRole(50, "VIP", position=60)
        self.guild.roles = [FakeRole(0, "@everyone"), role]
        self.guild.me.top_role.position = 50
        panel = self.open_channel_editor()

        await self.channel_button(panel, "general").callback(self.as_alice())
        await self.labeled_button(panel, "Next").callback(self.as_alice())
        await self.target_button(panel, "VIP").callback(self.as_alice())
        await self.labeled_button(panel, "Confirm").callback(self.as_alice())

        self.assertEqual(panel.stage, "targets")
        self.assertIn("top role has to sit above it", panel.build_embed().description)

    async def test_finish_writes_each_changed_permission_with_progress(self):
        channel = FakeChannel(42, "general")
        self.guild.channels = [channel]
        first, second = FakeRole(10, "mods"), FakeRole(11, "vip")
        self.guild.roles = [FakeRole(0, "@everyone"), first, second]

        command_ix = await self.call(self.owner_cog, "edit_channel", self.as_alice())
        panel = command_ix.last["view"]
        await self.to_grid(panel, channel, roles=[first, second])
        await self.permission_button(panel, "add_reactions").callback(self.as_alice())

        apply_ix = self.as_alice()
        with mock.patch.object(self.owner_module, "APPLY_DELAY", 0), self.assertLogs(
            "economy.owner", level="INFO"
        ) as captured:
            await self.labeled_button(panel, "Finish").callback(apply_ix)

        self.assertEqual(panel.stage, "done")
        self.assertEqual([call["target"] for call in channel.permission_calls], [first, second])
        for call in channel.permission_calls:
            self.assertIsNone(call["reason"], "no audit-log reason should be sent")
            self.assertTrue(call["overwrite"].add_reactions)
            self.assertIsNone(call["overwrite"].view_channel)

        self.assertEqual(apply_ix.last["kind"], "response.edit")
        self.assertIn(
            "0/2 roles/users finished, 0/2 permissions done",
            apply_ix.last["embed"].description,
        )
        edits = [record for record in command_ix.sent if record["kind"] == "message.edit"]
        self.assertIn(
            "1/2 roles/users finished, 1/2 permissions done", edits[0]["embed"].description
        )
        self.assertIn(
            "2/2 roles/users finished, 2/2 permissions done", edits[1]["embed"].description
        )
        final = edits[2]["embed"]
        self.assertIn(
            "Applied **2/2** permissions to **2/2** roles/users on **#general**.",
            final.description,
        )
        self.assertEqual(final.colour.value, GREEN)
        joined = "\n".join(captured.output)
        self.assertIn("EDIT-CHANNEL apply by <@1>: allowed=True targets=2", joined)

    async def test_finish_reports_targets_it_could_not_write(self):
        channel = FakeChannel(42, "general")
        channel.fail_permissions = True
        self.guild.channels = [channel]
        role = FakeRole(50, "VIP")
        self.guild.roles = [FakeRole(0, "@everyone"), role]

        command_ix = await self.call(self.owner_cog, "edit_channel", self.as_alice())
        panel = command_ix.last["view"]
        await self.to_grid(panel, channel, roles=[role])
        await self.permission_button(panel, "add_reactions").callback(self.as_alice())

        with mock.patch.object(self.owner_module, "APPLY_DELAY", 0):
            await self.labeled_button(panel, "Finish").callback(self.as_alice())

        self.assertTrue(panel.failed)
        edits = [record for record in command_ix.sent if record["kind"] == "message.edit"]
        final = edits[-1]["embed"]
        self.assertIn(
            "Applied **0/1** permissions to **0/1** roles/users on **#general**.",
            final.description,
        )
        self.assertIn("❌ Couldn't update: <@&50>", final.description)
        self.assertEqual(final.colour.value, RED)

    async def test_finish_keeps_permissions_the_grid_never_touched(self):
        channel = FakeChannel(42, "general")
        self.guild.channels = [channel]
        first, second = FakeRole(10, "mods"), FakeRole(11, "vip")
        self.guild.roles = [FakeRole(0, "@everyone"), first, second]
        existing = discord.PermissionOverwrite()
        existing.view_channel = False
        channel.overwrites[second.id] = existing

        panel = await self.to_grid(self.open_channel_editor(), channel, roles=[first, second])
        await self.permission_button(panel, "add_reactions").callback(self.as_alice())

        with mock.patch.object(self.owner_module, "APPLY_DELAY", 0):
            await self.labeled_button(panel, "Finish").callback(self.as_alice())

        self.assertTrue(channel.overwrites[first.id].add_reactions)
        self.assertIsNone(channel.overwrites[first.id].view_channel)
        self.assertTrue(channel.overwrites[second.id].add_reactions)
        self.assertFalse(
            channel.overwrites[second.id].view_channel,
            "a permission the grid never changed must stay as it was",
        )
        self.assertEqual(len(channel.permission_calls), 2)

    async def test_finish_says_so_when_there_is_nothing_to_write(self):
        channel = FakeChannel(42, "general")
        self.guild.channels = [channel]
        role = FakeRole(50, "VIP")
        self.guild.roles = [FakeRole(0, "@everyone"), role]

        command_ix = await self.call(self.owner_cog, "edit_channel", self.as_alice())
        panel = command_ix.last["view"]
        await self.to_grid(panel, channel, roles=[role])

        with mock.patch.object(self.owner_module, "APPLY_DELAY", 0):
            await self.labeled_button(panel, "Finish").callback(self.as_alice())

        self.assertEqual(channel.permission_calls, [])
        edits = [record for record in command_ix.sent if record["kind"] == "message.edit"]
        final = edits[-1]["embed"]
        self.assertIn("Nothing to change", final.description)
        self.assertEqual(final.colour.value, GREEN)

    async def test_more_repeats_the_cycle_for_extra_targets(self):
        channel = FakeChannel(42, "general")
        self.guild.channels = [channel]
        first, second, third = FakeRole(10, "mods"), FakeRole(11, "vip"), FakeRole(12, "staff")
        self.guild.roles = [FakeRole(0, "@everyone"), first, second, third]
        panel = await self.to_grid(self.open_channel_editor(), channel, roles=[first, second])

        with mock.patch.object(self.owner_module, "APPLY_DELAY", 0):
            await self.labeled_button(panel, "Finish").callback(self.as_alice())

        self.assertEqual(panel.stage, "done")
        await self.labeled_button(panel, "More").callback(self.as_alice())

        self.assertEqual(panel.stage, "targets")
        self.assertEqual(panel.targets, [first, second])
        queued = [
            item.target
            for item in panel.children
            if isinstance(item, self.owner_module.TargetToggleButton) and item.selected
        ]
        self.assertEqual(queued, [first, second])

        await self.target_button(panel, "staff").callback(self.as_alice())
        await self.labeled_button(panel, "Confirm").callback(self.as_alice())

        self.assertEqual(panel.stage, "grid")
        self.assertEqual(panel.targets, [first, second, third])

    async def test_step_one_queues_several_channels_for_one_run(self):
        general = FakeChannel(1, "general")
        random_channel = FakeChannel(2, "random")
        self.guild.channels = [general, random_channel]
        role = FakeRole(50, "VIP")
        self.guild.roles = [FakeRole(0, "@everyone"), role]

        panel = self.open_channel_editor()
        await self.channel_button(panel, "general").callback(self.as_alice())
        await self.channel_button(panel, "random").callback(self.as_alice())

        self.assertEqual(panel.stage, "channel")
        self.assertEqual(panel.picked_channels, [general, random_channel])
        self.assertIn("2 selected", panel.build_embed().footer.text)

        await self.labeled_button(panel, "Next").callback(self.as_alice())
        await self.target_button(panel, "VIP").callback(self.as_alice())
        await self.labeled_button(panel, "Confirm").callback(self.as_alice())

        embed = panel.build_embed()
        self.assertEqual(panel.stage, "grid")
        self.assertIn("**#general**, **#random**", embed.description)
        self.assertIn("Starting from **#general**", embed.description)

        await self.permission_button(panel, "add_reactions").callback(self.as_alice())
        with mock.patch.object(self.owner_module, "APPLY_DELAY", 0):
            await self.labeled_button(panel, "Finish").callback(self.as_alice())

        for channel in (general, random_channel):
            self.assertEqual(len(channel.permission_calls), 1, channel.name)
            self.assertTrue(channel.overwrites[role.id].add_reactions)
        self.assertEqual(
            panel.result,
            "Applied **2/2** permissions to **2/2** channel targets "
            "across **#general**, **#random**.",
        )
        self.assertFalse(panel.failed)

    async def test_a_channel_the_grid_never_touched_keeps_its_own_value(self):
        general = FakeChannel(1, "general")
        random_channel = FakeChannel(2, "random")
        self.guild.channels = [general, random_channel]
        role = FakeRole(50, "VIP")
        self.guild.roles = [FakeRole(0, "@everyone"), role]
        hidden = discord.PermissionOverwrite()
        hidden.view_channel = False
        random_channel.overwrites[role.id] = hidden

        panel = await self.to_grid(
            self.open_channel_editor(), general, random_channel, roles=[role]
        )
        await self.permission_button(panel, "add_reactions").callback(self.as_alice())

        with mock.patch.object(self.owner_module, "APPLY_DELAY", 0):
            await self.labeled_button(panel, "Finish").callback(self.as_alice())

        self.assertTrue(general.overwrites[role.id].add_reactions)
        self.assertTrue(random_channel.overwrites[role.id].add_reactions)
        self.assertIsNone(general.overwrites[role.id].view_channel)
        self.assertFalse(
            random_channel.overwrites[role.id].view_channel,
            "a flag the grid never changed keeps each channel's own value",
        )

    async def test_more_resets_the_grid_back_to_the_states_it_started_from(self):
        channel = FakeChannel(42, "general")
        self.guild.channels = [channel]
        role = FakeRole(50, "VIP")
        self.guild.roles = [FakeRole(0, "@everyone"), role]

        panel = await self.to_grid(self.open_channel_editor(), channel, roles=[role])
        await self.permission_button(panel, "add_reactions").callback(self.as_alice())
        with mock.patch.object(self.owner_module, "APPLY_DELAY", 0):
            await self.labeled_button(panel, "Finish").callback(self.as_alice())

        self.assertTrue(channel.overwrites[role.id].add_reactions)

        await self.labeled_button(panel, "More").callback(self.as_alice())
        await self.labeled_button(panel, "Confirm").callback(self.as_alice())

        self.assertEqual(panel.stage, "grid")
        self.assertTrue(panel.seed["add_reactions"], "the grid restarts from what Discord has now")
        self.assertTrue(panel.rules["add_reactions"])

        await self.permission_button(panel, "add_reactions").callback(self.as_alice())
        self.assertFalse(panel.rules["add_reactions"])
        self.assertIn("add_reactions", panel.changed_flags)

        await self.permission_button(panel, "add_reactions").callback(self.as_alice())
        self.assertIsNone(panel.rules["add_reactions"])

        with mock.patch.object(self.owner_module, "APPLY_DELAY", 0):
            await self.labeled_button(panel, "Finish").callback(self.as_alice())

        self.assertIsNone(
            channel.overwrites[role.id].add_reactions,
            "the original state has to be reachable again in the same command",
        )
        self.assertTrue(channel.permission_calls)

    async def test_channel_panel_ignores_anyone_else(self):
        panel = self.open_channel_editor()
        ix = self.as_bob()

        self.assertFalse(await panel.interaction_check(ix))
        self.assertEqual(ix.last["content"], "Only the person who ran `/edit-channel` can use these buttons.")
        self.assertTrue(ix.last["ephemeral"])
        self.assertTrue(await panel.interaction_check(self.as_alice()))

    async def test_channel_panel_disables_every_button_when_it_times_out(self):
        panel = self.open_channel_editor()
        panel.message = FakeMessage([])

        await panel.on_timeout()

        self.assertTrue(all(item.disabled for item in panel.children))
        self.assertEqual(panel.message.sink[0]["view"], panel)

    # ------------------------------------------------------- owner command lock

    def setup_owner_lock(self, commands=None, guild_commands=None, guilds=None, permissions=None):
        """Wire the bot's reads, Bearer session, owner info and guild list for the lock tests."""
        http = FakeCommandHttp(commands, guild_commands, permissions)
        bearer = FakeBearerSession()
        guilds = guilds or {100: "Test Guild"}
        self.bot.http = http
        self.bot._bearer_http = bearer
        self.bot._connection._guilds = {
            guild_id: SimpleNamespace(id=guild_id, name=name) for guild_id, name in guilds.items()
        }
        self.bot._connection.application_id = 555
        self._orig_secret = config.DISCORD_CLIENT_SECRET
        config.DISCORD_CLIENT_SECRET = "test-secret"

        async def application_info():
            return SimpleNamespace(team=None, owner=SimpleNamespace(id=self.alice.id))

        async def change_presence(**kwargs):
            return None

        self.bot.application_info = application_info
        self.bot.change_presence = change_presence
        self.bot.owner_lock_done = False
        return bearer

    async def test_owner_lock_denies_everyone_and_allows_the_owner(self):
        bearer = self.setup_owner_lock([{"name": "edit-role", "id": 11}, {"name": "balance", "id": 12}])

        await self.bot.lock_owner_commands_everywhere()

        self.assertEqual(len(bearer.edits), 1)
        edit = bearer.edits[0]
        self.assertEqual(edit["command"], "11")
        self.assertEqual(edit["guild"], 100)
        permissions = edit["payload"]["permissions"]
        self.assertEqual(permissions[0], {"id": "100", "type": 1, "permission": False})
        self.assertIn({"id": str(self.alice.id), "type": 2, "permission": True}, permissions)

    async def test_owner_lock_leaves_an_already_locked_command_alone(self):
        wanted = [
            {"id": "100", "type": 1, "permission": False},
            {"id": str(self.alice.id), "type": 2, "permission": True},
        ]
        bearer = self.setup_owner_lock(
            [{"name": "edit-role", "id": 11}],
            permissions={(100, "11"): list(reversed(wanted))},
        )

        await self.bot.lock_owner_commands_everywhere()

        self.assertEqual(bearer.edits, [])
        self.assertEqual(len(self.bot.http.reads), 1)

    async def test_owner_lock_rewrites_a_command_whose_overwrites_differ(self):
        bearer = self.setup_owner_lock(
            [{"name": "edit-role", "id": 11}],
            permissions={(100, "11"): [{"id": "100", "type": 1, "permission": True}]},
        )

        await self.bot.lock_owner_commands_everywhere()

        self.assertEqual(len(bearer.edits), 1)
        self.assertFalse(bearer.edits[0]["payload"]["permissions"][0]["permission"])

    async def test_owner_lock_writes_with_a_bearer_token_not_the_bot_token(self):
        bearer = self.setup_owner_lock([{"name": "edit-role", "id": 11}])

        await self.bot.lock_owner_commands_everywhere()

        self.assertEqual(bearer.posts[0]["url"], botmod.TOKEN_URL)
        self.assertEqual(bearer.posts[0]["data"]["grant_type"], "client_credentials")
        self.assertEqual(
            bearer.posts[0]["data"]["scope"], "applications.commands.permissions.update"
        )
        self.assertEqual(bearer.posts[0]["auth"].login, "555")
        self.assertTrue(bearer.puts)
        self.assertEqual(bearer.puts[0]["headers"]["Authorization"], "Bearer bearer-token")
        self.assertEqual(
            bearer.puts[0]["url"],
            "https://discord.com/api/v10/applications/555/guilds/100/commands/11/permissions",
        )

    async def test_owner_lock_caches_the_bearer_token(self):
        bearer = self.setup_owner_lock([{"name": "edit-role", "id": 11}])

        await self.bot.lock_owner_commands_everywhere()
        await self.bot.lock_owner_commands_everywhere()

        self.assertEqual(len(bearer.posts), 1)
        self.assertEqual(len(bearer.edits), 2)

    async def test_owner_lock_covers_a_guilds_own_command_copies(self):
        bearer = self.setup_owner_lock(
            [{"name": "edit-role", "id": 11}],
            guild_commands=[{"name": "edit-role", "id": 99}],
        )

        await self.bot.lock_owner_commands_everywhere()

        self.assertEqual({edit["command"] for edit in bearer.edits}, {"11", "99"})

    async def test_owner_lock_allows_every_configured_owner_id(self):
        original = config.OWNER_IDS
        config.OWNER_IDS = {7}
        try:
            bearer = self.setup_owner_lock([{"name": "edit-role", "id": 11}])
            await self.bot.lock_owner_commands_everywhere()
        finally:
            config.OWNER_IDS = original

        allowed = [p for p in bearer.edits[0]["payload"]["permissions"] if p["permission"]]
        self.assertEqual([p["id"] for p in allowed], ["1", "7"])

    async def test_owner_lock_skips_a_guild_that_refuses_the_write(self):
        bearer = self.setup_owner_lock(
            [{"name": "edit-role", "id": 11}],
            guilds={100: "Test Guild", 200: "Second Guild"},
        )
        bearer.fail_put_with = {100: botmod.OwnerLockError(
            "permissions write refused: 403 Missing Access", 403
        )}

        with self.assertLogs("economy", level="WARNING") as captured:
            await self.bot.lock_owner_commands_everywhere()

        self.assertEqual(bearer.edits[0]["guild"], 200)
        output = "\n".join(captured.output)
        self.assertIn("Missing Access", output)
        self.assertIn("Test Guild", output)
        self.assertIn("stays admin-only there", output)

    async def test_owner_lock_stops_when_the_token_is_refused(self):
        bearer = self.setup_owner_lock(
            [{"name": "edit-role", "id": 11}],
            guilds={100: "Test Guild", 200: "Second Guild"},
        )
        bearer.token_status = 401

        with self.assertLogs("economy", level="WARNING") as captured:
            await self.bot.lock_owner_commands_everywhere()

        self.assertEqual(bearer.edits, [])
        output = "\n".join(captured.output)
        self.assertIn("token request failed: 401", output)
        self.assertIn("stay admin-only", output)

    async def test_owner_lock_retries_a_rate_limited_write(self):
        bearer = self.setup_owner_lock([{"name": "edit-role", "id": 11}])
        bearer.rate_limited_puts = 1

        await self.bot.lock_owner_commands_everywhere()

        self.assertEqual(len(bearer.edits), 1)

    async def test_owner_lock_stops_without_a_client_secret(self):
        bearer = self.setup_owner_lock([{"name": "edit-role", "id": 11}])
        config.DISCORD_CLIENT_SECRET = ""

        with self.assertLogs("economy", level="WARNING") as captured:
            await self.bot.lock_owner_commands_everywhere()

        self.assertEqual(bearer.posts, [])
        self.assertIn("DISCORD_CLIENT_SECRET", "\n".join(captured.output))

    async def test_owner_lock_survives_a_transient_api_failure(self):
        bearer = self.setup_owner_lock([{"name": "edit-role", "id": 11}])
        bearer.fail_put_with = botmod.OwnerLockError("permissions write refused: 500 Server Error", 500)

        with self.assertLogs("economy", level="WARNING"):
            await self.bot.lock_owner_commands_everywhere()

        self.assertEqual(bearer.edits, [])

    async def test_owner_lock_survives_a_failed_command_list(self):
        bearer = self.setup_owner_lock([{"name": "edit-role", "id": 11}])
        self.bot.http.fail_with = discord.HTTPException(
            SimpleNamespace(status=500, reason="Server Error"), "boom"
        )

        with self.assertLogs("economy", level="WARNING") as captured:
            await self.bot.lock_owner_commands_everywhere()

        self.assertEqual(bearer.edits, [])
        self.assertIn("Test Guild", "\n".join(captured.output))

    async def test_owner_lock_runs_once_when_the_bot_is_ready(self):
        bearer = self.setup_owner_lock([{"name": "edit-role", "id": 11}])

        await self.bot.on_ready()
        await self.bot.on_ready()

        self.assertTrue(self.bot.owner_lock_done)
        self.assertEqual(len(bearer.edits), 1)

    async def test_owner_lock_applies_when_the_bot_joins_a_guild_later(self):
        bearer = self.setup_owner_lock([{"name": "edit-role", "id": 11}])
        self.bot.owner_lock_done = True

        await self.bot.on_guild_join(SimpleNamespace(id=200, name="Second Guild"))

        self.assertEqual(len(bearer.edits), 1)
        self.assertEqual(bearer.edits[0]["guild"], 200)

    async def test_owner_lock_ignores_guild_joins_before_the_first_login(self):
        bearer = self.setup_owner_lock([{"name": "edit-role", "id": 11}])

        await self.bot.on_guild_join(SimpleNamespace(id=200, name="Second Guild"))

        self.assertEqual(bearer.edits, [])

    async def test_owner_lock_closes_its_session_on_shutdown(self):
        bearer = self.setup_owner_lock([{"name": "edit-role", "id": 11}])

        await self.bot.close()

        self.assertTrue(bearer.closed)
        await self.bot.db.connect()

    async def test_shutdown_snapshots_the_database_only_once(self):
        await self.bot.close()
        await self.bot.close()

        subjects = (
            await asyncio.to_thread(
                subprocess.run,
                ["git", "log", "--format=%s"],
                cwd=self.bot.backups.directory,
                capture_output=True,
                encoding="utf-8",
                text=True,
                check=True,
            )
        ).stdout.splitlines()
        self.assertEqual(len(subjects), 1)
        self.assertTrue(subjects[0].startswith("shutdown"))
        await self.bot.db.connect()

    async def test_the_autosave_loop_publishes_while_the_bot_runs(self):
        original = config.AUTOSAVE_SECONDS
        config.AUTOSAVE_SECONDS = 0.05
        try:
            self.bot._autosave_task = asyncio.create_task(self.bot._autosave_loop())
            await asyncio.sleep(0.2)
            await self.bot.close()
        finally:
            config.AUTOSAVE_SECONDS = original

        subjects = (
            await asyncio.to_thread(
                subprocess.run,
                ["git", "log", "--format=%s"],
                cwd=self.bot.backups.directory,
                capture_output=True,
                encoding="utf-8",
                text=True,
                check=True,
            )
        ).stdout.splitlines()
        self.assertTrue(any(subject.startswith("autosave") for subject in subjects))
        self.assertTrue(subjects[0].startswith("shutdown"))
        await self.bot.db.connect()

    async def test_the_shutdown_command_is_owner_only(self):
        with self.assertLogs("economy.owner", level="INFO") as captured:
            ix = await self.call(self.owner_cog, "shutdown", self.as_bob())

        self.assertEqual(ix.sent[0]["kind"], "response")
        self.assertTrue(ix.sent[0]["ephemeral"])
        self.assertIn("owner only", ix.last_embed.description.lower())
        self.assertIn("allowed=False", captured.output[-1])
        self.assertFalse(self.bot._backup_done)

    async def test_the_shutdown_command_saves_the_economy_before_stopping(self):
        with self.assertLogs("economy.owner", level="INFO") as captured:
            ix = await self.call(self.owner_cog, "shutdown", self.as_alice())

        self.assertEqual(ix.sent[0]["kind"], "response")
        self.assertTrue(ix.sent[0]["ephemeral"])
        self.assertIn("shutting down", ix.last_embed.title.lower())
        self.assertIn("saving the economy and closing the bot", captured.output[-1])
        self.assertTrue(self.bot._backup_done)
        self.assertFalse(self.bot.backups.has_backup)

        subjects = (
            await asyncio.to_thread(
                subprocess.run,
                ["git", "log", "--format=%s"],
                cwd=self.bot.backups.directory,
                capture_output=True,
                encoding="utf-8",
                text=True,
                check=True,
            )
        ).stdout.splitlines()
        self.assertTrue(subjects[0].startswith("shutdown"))
        await self.bot.db.connect()

    async def test_a_recovered_backup_is_reported_to_the_owner(self):
        self.bot.backups.recovered_at = "2026-12-15 17:31:56"
        sent: list[str] = []

        class Owner:
            id = 7

            async def send(self, text: str) -> None:
                sent.append(text)

        owner = Owner()
        self.bot.owner_user_ids = mock.AsyncMock(return_value={"7"})
        self.bot.get_user = lambda user_id: owner

        await self.bot.report_recovered_backup()
        await self.bot.report_recovered_backup()

        self.assertEqual(len(sent), 1)
        self.assertIn("2026-12-15 17:31:56", sent[0])

    async def test_a_clean_start_reports_nothing(self):
        self.bot.backups.recovered_at = None
        self.bot.owner_user_ids = mock.AsyncMock(return_value={"7"})

        await self.bot.report_recovered_backup()

        self.bot.owner_user_ids.assert_not_awaited()

    async def test_owner_group_is_hidden_from_non_administrators(self):
        hidden = discord.Permissions(administrator=True)
        self.assertEqual(self.owner_cog.owner.default_permissions, hidden)
        self.assertEqual(self.owner_cog.database.default_permissions, hidden)

    async def test_every_owner_command_is_covered_by_the_lock(self):
        names = {self.owner_cog.owner.name}
        names.add(self.economy.register.name)
        names.add(self.owner_cog.database.name)
        names.update(
            command.name
            for command in (
                self.owner_cog.give_role,
                self.owner_cog.make_role,
                self.owner_cog.move_role,
                self.owner_cog.delete_role,
                self.owner_cog.edit_role,
                self.owner_cog.edit_channel,
            )
        )
        names.add(owner_mod.hijack_reply.name)
        names.add(owner_mod.delete_message.name)
        names.add(owner_mod.timeout_member.name)

        missing = names - set(config.OWNER_COMMANDS)
        self.assertFalse(missing, f"unlocked owner commands: {sorted(missing)}")

    async def test_database_check_walks_through_every_step(self):
        with self.assertLogs("economy.owner", level="INFO") as captured:
            ix = await self.call(self.owner_cog, "database_check", self.as_alice())

        self.assertEqual(ix.sent[0]["kind"], "response")
        self.assertTrue(ix.sent[0]["ephemeral"])
        self.assertTrue(all(record["kind"] == "original.edit" for record in ix.sent[1:]))

        first = ix.sent[0]["embed"]
        self.assertEqual(first.color.value, utils.BLUE)
        self.assertEqual(first.description.count("testing..."), 3)

        after_write = ix.sent[1]["embed"].description
        self.assertIn("**Write** - `", after_write)
        self.assertEqual(after_write.count("testing..."), 2)

        after_read = ix.sent[2]["embed"].description
        self.assertIn("**Read** - `", after_read)
        self.assertEqual(after_read.count("testing..."), 1)

        final = ix.sent[-1]["embed"]
        self.assertEqual(final.color.value, GREEN)
        self.assertEqual(final.title, "🧪 Database check")
        self.assertNotIn("testing...", final.description)
        for label in ("**Write**", "**Read**", "**Delete**", "ms", "intact", "deleted"):
            self.assertIn(label, final.description)
        self.assertIn("allowed=True", "\n".join(captured.output))

        left = await self.bot.db._fetchall("SELECT * FROM db_check")
        self.assertEqual(left, [])

    async def test_database_check_reports_a_database_that_does_not_answer(self):
        async def explode(rounds: int = 10, on_step=None) -> dict:
            raise RuntimeError("Database is not connected. Call connect() first.")

        self.bot.db.probe = explode
        try:
            with self.assertLogs("economy.owner", level="INFO") as captured:
                ix = await self.call(self.owner_cog, "database_check", self.as_alice())
        finally:
            del self.bot.db.probe

        self.assertIn("didn't answer", ix.last_embed.description)
        self.assertIn("not connected", ix.last_embed.description)
        self.assertTrue(ix.last["ephemeral"])
        self.assertIn("allowed=True", "\n".join(captured.output))

    async def test_database_info_describes_the_storage_but_never_the_path(self):
        with self.assertLogs("economy.owner", level="INFO") as captured:
            ix = await self.call(self.owner_cog, "database_info", self.as_alice())

        self.assertTrue(ix.last["ephemeral"])
        body = ix.last_embed.description
        folder = str(Path(self.bot.db.path).resolve().parent)
        self.assertNotIn(folder, body)
        self.assertNotIn(Path(self.bot.db.path).name, body)
        self.assertNotIn("\\", body)
        self.assertIn("**File size**", body)

        storage = next(line for line in body.splitlines() if line.startswith("**Storage**"))
        self.assertNotIn("\\", storage)
        self.assertNotIn("/", storage)
        drive = next((line for line in body.splitlines() if line.startswith("**Drive**")), "")
        if drive:
            self.assertEqual(drive.count(":"), 1, drive)
        self.assertIn("allowed=True", "\n".join(captured.output))

    async def test_database_commands_refuse_anyone_but_the_owner(self):
        for name in ("database_check", "database_info"):
            with self.assertLogs("economy.owner", level="INFO") as captured:
                ix = await self.call(self.owner_cog, name, self.as_bob())
            self.assertTrue(ix.denied, name)
            self.assertIn("allowed=False", "\n".join(captured.output))

    async def test_hijack_posts_a_plain_message_and_replies_privately(self):
        original = config.HIJACK_TYPE_DELAY
        config.HIJACK_TYPE_DELAY = (0, 0)
        try:
            ix = await self.call(self.owner_cog, "hijack", self.as_alice(), text="hi guys")
        finally:
            config.HIJACK_TYPE_DELAY = original

        self.assertEqual(ix.last["kind"], "response")
        self.assertTrue(ix.last["ephemeral"])
        self.assertIn("Message sent", ix.last["content"])

        self.assertEqual(len(ix.channel.sent), 1)
        posted = ix.channel.sent[0]
        self.assertEqual(posted["content"], "hi guys")
        self.assertIsNone(posted["embed"])  # a plain message, not a styled command reply
        self.assertEqual(ix.channel.history, ["hi guys"])

    async def test_hijack_types_the_message_out_behind_a_cursor(self):
        original_delay = config.HIJACK_TYPE_DELAY
        original_refresh = config.HIJACK_REFRESH
        config.HIJACK_TYPE_DELAY = (0.04, 0.04)
        config.HIJACK_REFRESH = 0.05
        try:
            started = time.perf_counter()
            ix = await self.call(self.owner_cog, "hijack", self.as_alice(), text="type type")
            elapsed = time.perf_counter() - started
        finally:
            config.HIJACK_TYPE_DELAY = original_delay
            config.HIJACK_REFRESH = original_refresh

        self.assertGreaterEqual(elapsed, 0.35)  # 9 letters x 0.04s, never faster

        history = ix.channel.history
        self.assertEqual(history[0], "▌")
        self.assertEqual(history[-1], "type type")
        self.assertGreaterEqual(len(history), 3)
        for body in history[1:-1]:
            self.assertTrue(body.endswith("▌"), f"a half-typed message keeps the cursor: {history}")
            self.assertTrue(
                "type type".startswith(body.rstrip("▌")),
                f"the text only ever grows: {history}",
            )
        self.assertEqual(ix.channel.sent[0]["content"], "type type")

    async def test_hijack_refresh_setting_decides_how_often_it_repaints(self):
        original_delay = config.HIJACK_TYPE_DELAY
        original_refresh = config.HIJACK_REFRESH
        config.HIJACK_TYPE_DELAY = (0.1, 0.1)
        config.HIJACK_REFRESH = 0.9  # slower than the four letters, so it repaints once
        try:
            ix = await self.call(self.owner_cog, "hijack", self.as_alice(), text="test")
        finally:
            config.HIJACK_TYPE_DELAY = original_delay
            config.HIJACK_REFRESH = original_refresh

        self.assertEqual(ix.channel.history, ["▌", "test"])

    def test_hijack_type_schedule_scales_with_the_letter_count(self):
        original = config.HIJACK_TYPE_DELAY
        config.HIJACK_TYPE_DELAY = (0.1, 0.2)
        try:
            moments = self.owner_cog._type_schedule("abcd")
            two = self.owner_cog._type_schedule("ab")[-1]
            ten = self.owner_cog._type_schedule("abcdefghij")[-1]
        finally:
            config.HIJACK_TYPE_DELAY = original
        self.assertEqual(len(moments), 4)
        self.assertEqual(moments, sorted(moments))
        self.assertGreaterEqual(two, 0.2)
        self.assertLessEqual(two, 0.4)
        self.assertGreaterEqual(ten, 1.0)
        self.assertLessEqual(ten, 2.0)

    async def test_hijack_reports_when_the_channel_is_unreachable(self):
        async def boom(content, **kwargs):
            raise discord.HTTPException(
                SimpleNamespace(status=403, reason="Missing Access"), "bot is not in this channel"
            )

        original = config.HIJACK_TYPE_DELAY
        config.HIJACK_TYPE_DELAY = (0, 0)
        ix = self.as_alice()
        ix.channel = SimpleNamespace(send=boom)
        try:
            await self.call(self.owner_cog, "hijack", ix, text="hi guys")
        finally:
            config.HIJACK_TYPE_DELAY = original

        self.assertEqual(ix.last["kind"], "original.edit")
        self.assertIn("Couldn't post", ix.last["content"])

    async def test_hijack_keeps_the_message_when_repainting_fails(self):
        class GrumpyChannel(FakeChannel):
            async def send(self, content=None, **kwargs):
                message = await super().send(content, **kwargs)

                async def fail(**_kwargs):
                    raise discord.HTTPException(
                        SimpleNamespace(status=403, reason="Forbidden"), "cannot edit"
                    )

                message.edit = fail
                return message

        original_delay = config.HIJACK_TYPE_DELAY
        original_refresh = config.HIJACK_REFRESH
        config.HIJACK_TYPE_DELAY = (0.1, 0.1)
        config.HIJACK_REFRESH = 0.1
        ix = self.as_alice()
        ix.channel = GrumpyChannel()
        try:
            with self.assertLogs("economy.owner", level="INFO") as captured:
                await self.call(self.owner_cog, "hijack", ix, text="hi guys")
        finally:
            config.HIJACK_TYPE_DELAY = original_delay
            config.HIJACK_REFRESH = original_refresh

        self.assertEqual(ix.last["content"], "📨 Message sent")
        self.assertEqual(ix.channel.history, ["▌"])
        joined = "\n".join(captured.output)
        self.assertIn("stopped typing early", joined)

    async def call_hijack_reply(self, interaction, message):
        """Right-click menus live outside the cog, so they are driven directly."""
        await owner_mod.hijack_reply.callback(interaction, message)
        return interaction

    async def test_hijack_reply_is_one_shot(self):
        original = config.HIJACK_TYPE_DELAY
        config.HIJACK_TYPE_DELAY = (0, 0)
        try:
            target = FakeRightClickMessage(self.channel)

            ix = await self.call_hijack_reply(self.as_alice(), target)
            self.assertTrue(ix.last["ephemeral"])
            self.assertIn("Reply mode **ON**", ix.last["content"])

            ix = await self.call(self.owner_cog, "hijack", self.as_alice(), text="hi guys")
            posted = ix.channel.sent[0]
            self.assertEqual(posted["content"], "hi guys")
            self.assertIsInstance(posted["reference"], discord.MessageReference)
            self.assertEqual(posted["reference"].message_id, 77)
            self.assertIsNone(self.owner_cog.reply_target)

            ix = await self.call(self.owner_cog, "hijack", self.as_alice(), text="normal one")
            posted = ix.channel.sent[0]
            self.assertEqual(posted["content"], "normal one")
            self.assertIsNone(posted["reference"])
        finally:
            config.HIJACK_TYPE_DELAY = original

    async def test_hijack_reply_can_be_cancelled_before_use(self):
        original = config.HIJACK_TYPE_DELAY
        config.HIJACK_TYPE_DELAY = (0, 0)
        try:
            target = FakeRightClickMessage(self.channel)
            await self.call_hijack_reply(self.as_alice(), target)

            ix = await self.call_hijack_reply(self.as_alice(), target)
            self.assertTrue(ix.last["ephemeral"])
            self.assertIn("Reply mode **OFF**", ix.last["content"])
            self.assertIsNone(self.owner_cog.reply_target)

            ix = await self.call(self.owner_cog, "hijack", self.as_alice(), text="plain")
            self.assertIsNone(ix.channel.sent[0]["reference"])
        finally:
            config.HIJACK_TYPE_DELAY = original

    async def test_hijack_ignores_a_reply_target_from_another_channel(self):
        original = config.HIJACK_TYPE_DELAY
        config.HIJACK_TYPE_DELAY = (0, 0)
        try:
            target = FakeRightClickMessage(FakeChannel(channel_id=999))
            await self.call_hijack_reply(self.as_alice(), target)

            ix = await self.call(self.owner_cog, "hijack", self.as_alice(), text="hi guys")
            self.assertEqual(ix.channel.sent[0]["content"], "hi guys")
            self.assertIsNone(ix.channel.sent[0]["reference"])
            self.assertIsNone(self.owner_cog.reply_target)
        finally:
            config.HIJACK_TYPE_DELAY = original

    def guild_channel(
        self,
        channel_id: int,
        name: str,
        *,
        ctype=discord.ChannelType.text,
        position: int = 0,
    ) -> FakeChannel:
        channel = FakeChannel(channel_id, name)
        channel.type = ctype
        channel.position = position
        return channel

    def channel_buttons(self, picker):
        return [
            child
            for child in picker.children
            if isinstance(child, self.owner_module.HijackChannelButton)
        ]

    def picker_page_button(self, picker, label: str):
        return next(
            child
            for child in picker.children
            if isinstance(child, self.owner_module.HijackPageButton) and child.label == label
        )

    async def test_hijack_channel_picker_lists_channels_and_posts_to_the_clicked_one(self):
        general = self.guild_channel(501, "general", position=0)
        voice = self.guild_channel(
            502, "Lounge", ctype=discord.ChannelType.voice, position=1
        )
        category = self.guild_channel(
            503, "Info", ctype=discord.ChannelType.category, position=0
        )
        self.guild.channels = [voice, category, general]
        ix = self.as_alice()
        with mock.patch.object(config, "HIJACK_CHANNEL_PICKER", True), mock.patch.object(
            config, "HIJACK_TYPE_DELAY", (0, 0)
        ):
            ix = await self.call(self.owner_cog, "hijack", ix, text="hello there")
            self.assertEqual(ix.last["kind"], "response")
            self.assertTrue(ix.last["ephemeral"])
            self.assertIn("pick a channel", ix.last_embed.title)
            picker = ix.last["view"]
            self.assertEqual(picker.channels, [general, voice])
            self.assertEqual(
                [button.label for button in self.channel_buttons(picker)],
                ["#general", "🔊 Lounge"],
            )
            self.assertEqual(ix.channel.sent, [], "nothing is posted until a channel is picked")
            self.assertEqual(general.sent, [])

            click = self.as_alice()
            voice_button = next(
                button for button in self.channel_buttons(picker) if button.channel is voice
            )
            await voice_button.callback(click)

        self.assertEqual(voice.sent[-1]["content"], "hello there")
        self.assertIsNone(voice.sent[-1]["reference"])
        self.assertEqual(general.sent, [])
        self.assertTrue(picker.done)
        self.assertTrue(picker.is_finished())
        self.assertEqual(picker.children, [])
        self.assertEqual(click.last["kind"], "original.edit")
        self.assertIn("Posted in <#502>", click.last_embed.description)

        # a second delivery does nothing
        before = len(voice.sent)
        await picker.deliver(voice, self.as_alice())
        self.assertEqual(len(voice.sent), before)

    async def test_hijack_channelpicker_option_opens_the_picker_even_when_config_is_off(self):
        general = self.guild_channel(501, "general")
        memes = self.guild_channel(502, "memes")
        self.guild.channels = [general, memes]
        with mock.patch.object(config, "HIJACK_CHANNEL_PICKER", False):
            ix = await self.call(
                self.owner_cog,
                "hijack",
                self.as_alice(),
                text="testing",
                channelpicker=True,
            )
        self.assertEqual(ix.last["kind"], "response")
        self.assertTrue(ix.last["ephemeral"])
        self.assertIn("pick a channel", ix.last_embed.title)
        self.assertEqual(ix.last["view"].channels, [general, memes])
        self.assertEqual(ix.channel.sent, [])
        self.assertEqual(general.sent, [])

    async def test_hijack_posts_directly_when_channelpicker_is_not_requested(self):
        self.guild.channels = [self.guild_channel(501, "general")]
        with mock.patch.object(config, "HIJACK_CHANNEL_PICKER", False), mock.patch.object(
            config, "HIJACK_TYPE_DELAY", (0, 0)
        ):
            ix = await self.call(
                self.owner_cog,
                "hijack",
                self.as_alice(),
                text="testing",
                channelpicker=False,
            )
        self.assertIn("Message sent", ix.last["content"])
        self.assertIsNone(ix.last.get("view"))
        self.assertEqual(ix.channel.sent[-1]["content"], "testing")

    async def test_hijack_command_exposes_the_channelpicker_parameter(self):
        command = self.owner_cog.hijack
        self.assertEqual(
            [parameter.name for parameter in command.parameters],
            ["text", "attachment", "channelpicker"],
        )
        flag = command.get_parameter("channelpicker")
        self.assertIs(flag.type, discord.AppCommandOptionType.boolean)
        self.assertFalse(flag.required)
        self.assertFalse(flag.default)
        self.assertIn("channel", flag.description.lower())

    async def test_hijack_picker_ignores_anyone_else(self):
        general = self.guild_channel(501, "general")
        self.guild.channels = [general]
        with mock.patch.object(config, "HIJACK_CHANNEL_PICKER", True):
            ix = await self.call(self.owner_cog, "hijack", self.as_alice(), text="secret")
        picker = ix.last["view"]

        bob = self.as_bob()
        self.assertFalse(await picker.interaction_check(bob))
        self.assertEqual(bob.last["content"], "Only the person who ran `/hijack` can pick a channel.")
        self.assertTrue(bob.last["ephemeral"])
        self.assertTrue(await picker.interaction_check(self.as_alice()))
        self.assertFalse(picker.done)
        self.assertEqual(general.sent, [])

    async def test_hijack_picker_cancel_and_timeout_post_nothing(self):
        general = self.guild_channel(501, "general")
        self.guild.channels = [general]
        with mock.patch.object(config, "HIJACK_CHANNEL_PICKER", True):
            ix = await self.call(self.owner_cog, "hijack", self.as_alice(), text="hello")
            picker = ix.last["view"]
        click = self.as_alice()
        cancel = next(
            child for child in picker.children if isinstance(child, self.owner_module.HijackCancelButton)
        )
        await cancel.callback(click)
        self.assertTrue(picker.done)
        self.assertEqual(click.last["kind"], "response.edit")
        self.assertEqual(click.last_embed.title, "📨 Hijack cancelled")
        self.assertTrue(picker.is_finished())
        self.assertEqual(general.sent, [])

        with mock.patch.object(config, "HIJACK_CHANNEL_PICKER", True):
            ix = await self.call(self.owner_cog, "hijack", self.as_alice(), text="hello")
            timed = ix.last["view"]
        await timed.on_timeout()
        self.assertTrue(timed.done)
        self.assertTrue(timed.is_finished())
        self.assertEqual(timed.children, [])
        self.assertEqual(timed.message.sink[-1]["kind"], "message.edit")
        self.assertEqual(timed.message.sink[-1]["embed"].title, "📨 Hijack timed out")
        self.assertEqual(general.sent, [])
        edits = len(timed.message.sink)
        await timed.on_timeout()
        self.assertEqual(len(timed.message.sink), edits)

    async def test_hijack_picker_pages_through_many_channels(self):
        channels = [
            self.guild_channel(600 + index, f"room-{index:02d}", position=index)
            for index in range(25)
        ]
        self.guild.channels = list(reversed(channels))
        with mock.patch.object(config, "HIJACK_CHANNEL_PICKER", True):
            ix = await self.call(self.owner_cog, "hijack", self.as_alice(), text="hello")
            picker = ix.last["view"]

        self.assertEqual(picker.page_count, 2)
        self.assertEqual(picker.channels, channels)
        self.assertEqual(len(self.channel_buttons(picker)), 20)
        self.assertTrue(self.picker_page_button(picker, "Previous").disabled)
        self.assertFalse(self.picker_page_button(picker, "Next").disabled)
        self.assertIn("Page 1 of 2", picker.build_embed().footer.text)
        self.assertIn("25 channel(s)", picker.build_embed().footer.text)

        click = self.as_alice()
        await self.picker_page_button(picker, "Next").callback(click)
        self.assertEqual(picker.page, 1)
        self.assertEqual(
            [button.channel for button in self.channel_buttons(picker)], channels[20:]
        )
        self.assertFalse(self.picker_page_button(picker, "Previous").disabled)
        self.assertTrue(self.picker_page_button(picker, "Next").disabled)
        self.assertEqual(click.last["kind"], "response.edit")
        self.assertIn("Page 2 of 2", click.last_embed.footer.text)

        await self.picker_page_button(picker, "Previous").callback(self.as_alice())
        self.assertEqual(picker.page, 0)
        self.assertEqual(
            [button.channel for button in self.channel_buttons(picker)], channels[:20]
        )

    async def test_hijack_picker_previews_text_or_attachment(self):
        self.guild.channels = [self.guild_channel(501, "general")]
        with mock.patch.object(config, "HIJACK_CHANNEL_PICKER", True):
            ix = await self.call(
                self.owner_cog,
                "hijack",
                self.as_alice(),
                attachment=FakeAttachment("meme.png"),
            )
            self.assertIn("[attachment: meme.png]", ix.last_embed.description)
            self.assertIn("Page 1 of 1", ix.last_embed.footer.text)
            self.assertIn("1 channel(s)", ix.last_embed.footer.text)

            ix = await self.call(
                self.owner_cog, "hijack", self.as_alice(), text="x" * 250
            )
            description = ix.last_embed.description
            self.assertNotIn("x" * 200, description)
            self.assertIn("x" * 199 + "…", description)

    async def test_hijack_picker_keeps_reply_mode_for_the_clicked_channel(self):
        general = self.guild_channel(501, "general")
        second = self.guild_channel(502, "memes")
        self.guild.channels = [general, second]
        with mock.patch.object(config, "HIJACK_CHANNEL_PICKER", True), mock.patch.object(
            config, "HIJACK_TYPE_DELAY", (0, 0)
        ):
            self.owner_cog.reply_target = FakeRightClickMessage(second)
            ix = await self.call(self.owner_cog, "hijack", self.as_alice(), text="reply here")
            self.assertIsNone(self.owner_cog.reply_target, "reply mode is one-shot")
            picker = ix.last["view"]
            click = self.as_alice()
            await next(
                button for button in self.channel_buttons(picker) if button.channel is second
            ).callback(click)
            posted = second.sent[-1]
            self.assertEqual(posted["content"], "reply here")
            self.assertIsInstance(posted["reference"], discord.MessageReference)
            self.assertEqual(posted["reference"].message_id, 77)
            self.assertEqual(general.sent, [])

            self.owner_cog.reply_target = FakeRightClickMessage(general)
            ix = await self.call(self.owner_cog, "hijack", self.as_alice(), text="plain")
            picker = ix.last["view"]
            click = self.as_alice()
            await next(
                button for button in self.channel_buttons(picker) if button.channel is second
            ).callback(click)
        self.assertEqual(second.sent[-1]["content"], "plain")
        self.assertIsNone(second.sent[-1]["reference"])
        self.assertIsNone(self.owner_cog.reply_target)

    async def test_hijack_picker_reports_an_unreachable_channel(self):
        locked = self.guild_channel(501, "locked")

        async def boom(content=None, **kwargs):
            raise discord.HTTPException(
                SimpleNamespace(status=403, reason="Missing Access"), "no access"
            )

        locked.send = boom
        self.guild.channels = [locked]
        with mock.patch.object(config, "HIJACK_CHANNEL_PICKER", True), mock.patch.object(
            config, "HIJACK_TYPE_DELAY", (0, 0)
        ):
            ix = await self.call(self.owner_cog, "hijack", self.as_alice(), text="hello")
            picker = ix.last["view"]
            click = self.as_alice()
            await self.channel_buttons(picker)[0].callback(click)
        self.assertTrue(picker.done)
        self.assertTrue(picker.is_finished())
        self.assertIn("Hijack failed", click.last_embed.title)
        self.assertIn("Couldn't post", click.last_embed.description)

    async def test_hijack_picker_falls_back_when_there_is_nothing_to_pick(self):
        category = self.guild_channel(
            503, "Info", ctype=discord.ChannelType.category
        )
        self.guild.channels = [category]
        with mock.patch.object(config, "HIJACK_CHANNEL_PICKER", True), mock.patch.object(
            config, "HIJACK_TYPE_DELAY", (0, 0)
        ):
            ix = await self.call(self.owner_cog, "hijack", self.as_alice(), text="fallback")
        self.assertEqual(ix.last["kind"], "response")
        self.assertIn("Message sent", ix.last["content"])
        self.assertTrue(ix.last["ephemeral"])
        self.assertEqual(ix.channel.sent[-1]["content"], "fallback")

    # --------------------------------------------------- delete message menu

    async def call_delete_message(self, interaction, message):
        """Right-click menus live outside the cog, so they are driven directly."""
        await self.owner_module.delete_message.callback(interaction, message)
        return interaction

    async def test_delete_message_is_owner_only_and_hidden(self):
        self.assertEqual(
            self.owner_module.delete_message.default_permissions,
            discord.Permissions(administrator=True),
        )
        target = FakeRightClickMessage(self.channel)

        with self.assertLogs("economy.owner", level="INFO") as captured:
            ix = await self.call_delete_message(self.as_bob(), target)

        self.assertTrue(ix.denied, ix.last_embed.description)
        self.assertIn("owner only", ix.last_embed.description.lower())
        self.assertIn("allowed=False", captured.output[-1])
        self.assertFalse(target.deleted)

    async def test_delete_message_deletes_the_message_and_logs_it(self):
        ix = self.as_alice()
        ix.app_permissions = discord.Permissions(manage_messages=True)
        target = FakeRightClickMessage(self.channel)

        with self.assertLogs("economy.owner", level="INFO") as captured:
            ix = await self.call_delete_message(ix, target)

        self.assertTrue(target.deleted)
        self.assertTrue(ix.last["ephemeral"])
        self.assertIn("Deleted that message", ix.last["content"])
        line = captured.output[-1]
        self.assertIn("DELETE-MESSAGE used by <@1>", line)
        self.assertIn("allowed=True", line)
        self.assertIn("message=Deleted https://discord.com/channels/100/1/77", line)

    async def test_delete_message_needs_manage_messages_in_a_server(self):
        ix = self.as_alice()
        target = FakeRightClickMessage(self.channel)

        with self.assertLogs("economy.owner", level="INFO") as captured:
            ix = await self.call_delete_message(ix, target)

        self.assertTrue(ix.denied, ix.last_embed.description)
        self.assertIn("Manage Messages", ix.last_embed.description)
        self.assertFalse(target.deleted)
        line = captured.output[-1]
        self.assertIn("allowed=True", line)
        self.assertIn("I need **Manage Messages** to delete that message.", line)

    async def test_delete_message_works_in_dms(self):
        ix = self.as_dm()
        ix.app_permissions = discord.Permissions.none()
        target = FakeRightClickMessage(FakeChannel())

        ix = await self.call_delete_message(ix, target)

        self.assertTrue(target.deleted)
        self.assertTrue(ix.last["ephemeral"])
        self.assertIn("Deleted that message", ix.last["content"])

    async def test_delete_message_reports_a_message_discord_wont_release(self):
        ix = self.as_alice()
        ix.app_permissions = discord.Permissions(manage_messages=True)
        target = FakeRightClickMessage(self.channel)
        target.fail_delete = discord.Forbidden(
            SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions"
        )

        with self.assertLogs("economy.owner", level="INFO") as captured:
            ix = await self.call_delete_message(ix, target)

        self.assertTrue(ix.denied, ix.last_embed.description)
        self.assertIn("won't let me delete", ix.last_embed.description)
        self.assertFalse(target.deleted)
        self.assertIn("message=Refused by Discord:", captured.output[-1])

    async def test_delete_message_handles_a_message_that_is_already_gone(self):
        ix = self.as_alice()
        ix.app_permissions = discord.Permissions(manage_messages=True)
        target = FakeRightClickMessage(self.channel)
        target.gone = True

        with self.assertLogs("economy.owner", level="INFO") as captured:
            ix = await self.call_delete_message(ix, target)

        self.assertFalse(ix.denied)
        self.assertIn("already gone", ix.last["content"])
        self.assertIn("message=Already gone:", captured.output[-1])

    # ------------------------------------------------------------ timeout menu

    def as_moderator(self) -> FakeInteraction:
        ix = self.as_alice()
        ix.app_permissions = discord.Permissions(moderate_members=True)
        return ix

    def reachable_member(self, user: FakeUser | None = None) -> FakeMember:
        """A member sitting in the guild, the way Discord hands them to the menu."""
        member = FakeMember(user if user is not None else self.bob)
        self.guild.put_member(member)
        return member

    async def open_timeout(self, target: FakeMember) -> FakeInteraction:
        ix = self.as_moderator()
        await self.owner_module.timeout_member.callback(ix, target)
        return ix

    def timeout_panel(self, ix: FakeInteraction):
        """The panel lives in the opener's DMs, where a timeout can't stop the buttons."""
        panel = self.alice.dms[-1]["view"]
        self.assertIsInstance(panel, self.owner_module.TimeoutPanel)
        self.assertIsNone(ix.last.get("view"), "the server only gets the confirmation")
        return panel

    async def test_timeout_menu_opens_a_panel_with_discords_presets(self):
        member = self.reachable_member()

        with self.assertLogs("economy.owner", level="INFO") as captured:
            ix = await self.open_timeout(member)

        self.assertTrue(ix.last["ephemeral"])
        self.assertIn("in your DMs", ix.last["embed"].description)
        panel = self.timeout_panel(ix)
        self.assertEqual(panel.member, member)
        self.assertEqual(panel.opener_id, self.alice.id)
        self.assertIsNotNone(panel.message)
        labels = [item.label for item in panel.children]
        self.assertEqual(
            labels, [label for label, _ in self.owner_module.TIMEOUT_PRESETS] + ["Lift the timeout"]
        )
        self.assertIn("opened the timeout panel for <@2>", "\n".join(captured.output))

    async def test_timeout_menu_keeps_the_panel_in_the_server_when_dms_are_closed(self):
        self.alice.fail_dm = True
        member = self.reachable_member()

        ix = await self.open_timeout(member)

        panel = ix.last["view"]
        self.assertIsInstance(panel, self.owner_module.TimeoutPanel)
        self.assertTrue(ix.last["ephemeral"])
        self.assertEqual(panel.member, member)
        self.assertIsNotNone(panel.message)

    async def test_timeout_panel_times_a_member_out_for_a_preset(self):
        member = self.reachable_member()
        ix = await self.open_timeout(member)
        panel = self.timeout_panel(ix)

        with self.assertLogs("economy.owner", level="INFO") as captured:
            await panel.children[0].callback(ix)

        self.assertIsInstance(member.timeout_until, datetime)
        left = (member.timeout_until - discord.utils.utcnow()).total_seconds()
        self.assertGreater(left, 55)
        self.assertLessEqual(left, 60)
        self.assertIsNone(member.timeout_reason, "no audit-log reason should be sent")

        self.assertEqual(ix.last["kind"], "response.edit")
        self.assertIn("stays muted for **60 seconds**", ix.last["embed"].description)
        self.assertTrue(all(item.disabled for item in panel.children))
        self.assertTrue(panel.is_finished())
        joined = "\n".join(captured.output)
        self.assertIn("timeout panel: target=<@2> preset=60 seconds", joined)
        self.assertIn("Timed out <@2> for 60 seconds", joined)

    async def test_timeout_panel_can_lift_a_timeout(self):
        member = self.reachable_member()
        member.timeout_until = discord.utils.utcnow() + timedelta(minutes=5)
        ix = await self.open_timeout(member)
        panel = self.timeout_panel(ix)

        await panel.children[-1].callback(ix)

        self.assertIsNone(member.timeout_until)
        self.assertEqual(ix.last["kind"], "response.edit")
        self.assertIn("can talk again", ix.last["embed"].description)

    async def test_timeout_panel_reports_a_role_it_cannot_reach(self):
        member = self.reachable_member()
        member.fail_timeout = True
        ix = await self.open_timeout(member)
        panel = self.timeout_panel(ix)

        with self.assertLogs("economy.owner", level="INFO") as captured:
            await panel.children[0].callback(ix)

        self.assertIsNone(member.timeout_until)
        self.assertEqual(ix.last["embed"].title, "Nope")
        self.assertIn("too low", ix.last["embed"].description)
        self.assertFalse(panel.is_finished(), "a refused press must leave the panel usable")
        self.assertFalse(any(item.disabled for item in panel.children))
        self.assertIn("refused - my role sits too low", "\n".join(captured.output))

    async def test_timeout_panel_is_only_for_the_person_who_opened_it(self):
        member = self.reachable_member()
        ix = await self.open_timeout(member)
        panel = self.timeout_panel(ix)

        stranger = self.as_bob()
        self.assertFalse(await panel.interaction_check(stranger))
        self.assertTrue(stranger.last["ephemeral"])
        self.assertIn("opened this panel", stranger.last["content"])

        self.assertTrue(await panel.interaction_check(self.as_alice()))

    async def test_timeout_menu_needs_a_server_and_moderate_members(self):
        dm = self.as_dm()
        dm.app_permissions = discord.Permissions(moderate_members=True)
        await self.owner_module.timeout_member.callback(dm, FakeMember(self.bob))
        self.assertTrue(dm.denied)
        self.assertIn("server", dm.last["embed"].description)

        ix = self.as_alice()  # manage_roles alone is not enough
        await self.owner_module.timeout_member.callback(ix, FakeMember(self.bob))
        self.assertTrue(ix.denied)
        self.assertIn("Moderate Members", ix.last["embed"].description)

    async def test_timeout_menu_refuses_a_stranger_but_opens_on_yourself(self):
        ix = self.as_moderator()
        await self.owner_module.timeout_member.callback(ix, FakeMember(FakeUser(7, "Ghost")))
        self.assertTrue(ix.denied)
        self.assertIn("isn't in this server", ix.last["embed"].description)

        me = self.reachable_member(self.alice)
        ix = self.as_moderator()
        await self.owner_module.timeout_member.callback(ix, me)
        self.assertFalse(ix.denied, ix.last_embed.description)
        panel = self.timeout_panel(ix)
        self.assertEqual(panel.member, me)

        await panel.children[0].callback(ix)
        self.assertIsNotNone(me.timeout_until)
        self.assertIsNone(me.timeout_reason, "no audit-log reason should be sent")


class SlowReplyTests(unittest.IsolatedAsyncioTestCase):
    """A command that takes too long answers with a loading message instead of nothing."""

    async def asyncSetUp(self) -> None:
        self._after = config.SLOW_REPLY_AFTER
        self._ttl = config.SLOW_REPLY_TTL
        config.SLOW_REPLY_AFTER = 0.01
        config.SLOW_REPLY_TTL = 0.05
        utils._pending.clear()
        self._tokens = (f"slow-{number}" for number in range(1000))

    async def asyncTearDown(self) -> None:
        await asyncio.sleep(0.2)
        config.SLOW_REPLY_AFTER = self._after
        config.SLOW_REPLY_TTL = self._ttl
        utils._pending.clear()

    def ix(self, name: str | None = "balance") -> FakeInteraction:
        interaction = FakeInteraction(FakeGuild(100), FakeUser(1, "Alice"))
        interaction.token = next(self._tokens)
        interaction.command = None if name is None else SimpleNamespace(qualified_name=name)
        interaction.dropped = 0

        async def delete_original_response() -> None:
            interaction.dropped += 1
            interaction.sent.append({"kind": "original.delete"})

        interaction.delete_original_response = delete_original_response
        return interaction

    @staticmethod
    def loading(interaction: FakeInteraction) -> list[dict]:
        return [
            record
            for record in interaction.sent
            if record["kind"] == "response"
            and record.get("embed") is not None
            and record["embed"].title == "⏳ Loading database"
        ]

    def quiet_watcher(self, interaction: FakeInteraction) -> asyncio.Task:
        """Track a command whose placeholder can never fire during this test."""
        config.SLOW_REPLY_AFTER = 10
        utils.watch_interaction(interaction)
        return next(iter(utils._pending.values())).task

    async def stop_watcher(self, watcher: asyncio.Task) -> None:
        config.SLOW_REPLY_AFTER = 0.01
        watcher.cancel()
        with suppress(asyncio.CancelledError):
            await watcher

    async def test_a_slow_command_loads_first_and_is_then_taken_over_by_the_reply(self):
        interaction = self.ix()
        utils.watch_interaction(interaction)
        await asyncio.sleep(0.05)

        placeholders = self.loading(interaction)
        self.assertEqual(len(placeholders), 1)
        self.assertIn("Please wait till it loads", placeholders[0]["embed"].description)

        embed = utils.base_embed("💰 Balance", "Wallet: 500")
        await utils.send(interaction, embed)

        self.assertEqual(interaction.sent[-1]["kind"], "original.edit")
        self.assertIn("took", interaction.sent[-1]["embed"].footer.text)
        self.assertIn("second(s) to output", interaction.sent[-1]["embed"].footer.text)
        self.assertEqual(len(interaction.sent), 2)
        self.assertEqual(utils._pending, {})

    async def test_a_quick_command_is_left_alone(self):
        interaction = self.ix()
        watcher = self.quiet_watcher(interaction)

        embed = utils.base_embed("💰 Balance", "Wallet: 500")
        await utils.send(interaction, embed)

        self.assertEqual(len(interaction.sent), 1)
        self.assertEqual(interaction.sent[0]["kind"], "response")
        self.assertNotIn("took", embed.footer.text)
        await asyncio.sleep(0.05)
        self.assertEqual(len(interaction.sent), 1, "the placeholder must never appear")
        self.assertEqual(utils._pending, {})
        await self.stop_watcher(watcher)

    async def test_a_private_reply_drops_the_public_placeholder(self):
        interaction = self.ix()
        utils.watch_interaction(interaction)
        await asyncio.sleep(0.05)

        await utils.send(interaction, utils.error_embed("Nope"), ephemeral=True)

        self.assertEqual(
            [record["kind"] for record in interaction.sent],
            ["response", "original.delete", "followup"],
        )
        self.assertTrue(interaction.sent[-1]["ephemeral"])
        self.assertIn("took", interaction.sent[-1]["embed"].footer.text)

    async def test_owner_commands_get_a_private_placeholder(self):
        for name in ("register", "owner give-money"):
            interaction = self.ix(name)
            utils.watch_interaction(interaction)
            await asyncio.sleep(0.05)

            self.assertEqual(len(self.loading(interaction)), 1)
            self.assertTrue(interaction.sent[0]["ephemeral"], name)

            await utils.send(
                interaction, utils.success_embed("Registered", "Done"), ephemeral=True
            )
            self.assertEqual(interaction.sent[-1]["kind"], "original.edit")
            self.assertEqual(utils._pending, {})

    async def test_a_deferred_command_still_thinks_and_reports_the_time(self):
        interaction = self.ix()
        utils.watch_interaction(interaction)
        await utils.defer(interaction)
        await asyncio.sleep(0.05)

        self.assertEqual(interaction.sent[0]["kind"], "defer")
        self.assertEqual(self.loading(interaction), [])

        embed = utils.base_embed("💰 Richest players", "1. Alice")
        await utils.send(interaction, embed)

        self.assertEqual(interaction.sent[-1]["kind"], "followup")
        self.assertIn("took", interaction.sent[-1]["embed"].footer.text)
        self.assertEqual(utils._pending, {})

    async def test_deferring_after_the_placeholder_skips_the_defer_but_keeps_one_message(self):
        interaction = self.ix()
        utils.watch_interaction(interaction)
        await asyncio.sleep(0.05)

        await utils.defer(interaction)

        self.assertEqual(len(self.loading(interaction)), 1)
        self.assertEqual(interaction.sent[0]["kind"], "response")
        await utils.send(interaction, utils.base_embed("💰 Richest players", "1. Alice"))
        self.assertEqual(interaction.sent[-1]["kind"], "original.edit")
        self.assertEqual(len(interaction.sent), 2)

    async def test_a_command_that_answers_on_its_own_is_left_alone(self):
        interaction = self.ix()
        utils.watch_interaction(interaction)
        await interaction.response.send_message("Rolling...")
        await asyncio.sleep(0.05)

        self.assertEqual(len(interaction.sent), 1)
        self.assertEqual(self.loading(interaction), [])
        self.assertEqual(utils._pending, {})

    async def test_only_slash_commands_start_the_timer(self):
        component = self.ix()
        component.type = discord.InteractionType.component
        await botmod.EconomyBot.on_interaction(SimpleNamespace(), component)
        self.assertEqual(utils._pending, {})

        command = self.ix()
        command.type = discord.InteractionType.application_command
        await botmod.EconomyBot.on_interaction(SimpleNamespace(), command)
        self.assertEqual(len(utils._pending), 1)

    async def test_a_failed_placeholder_leaves_the_real_reply_untouched(self):
        interaction = self.ix()
        interaction.response.fail_once = discord.HTTPException(
            SimpleNamespace(status=500, reason="boom"), "boom"
        )
        utils.watch_interaction(interaction)
        await asyncio.sleep(0.05)

        self.assertEqual(self.loading(interaction), [])
        await utils.send(interaction, utils.base_embed("💰 Balance", "Wallet: 500"))
        self.assertEqual(interaction.sent[-1]["kind"], "response")
        self.assertEqual(utils._pending, {})


if __name__ == "__main__":
    unittest.main()
