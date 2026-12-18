"""Owner-only maintenance commands: mint coins, wipe wallets, move items."""

from __future__ import annotations

import asyncio
import logging
import random
import sqlite3
import time
from datetime import timedelta
from typing import Any, Literal

import discord
from discord import app_commands
from discord.ext import commands

import config
from utils import GREEN, RED, base_embed, coins, deny, error_embed, send, success_embed

log = logging.getLogger("economy.owner")

MAX_AMOUNT = 1_000_000_000
MAX_QTY = 100
HIJACK_FAILED = "❌ Couldn't post that here - the bot has no access to this channel."
HIJACK_CURSOR = "\N{LEFT HALF BLOCK}"
HIJACK_PICKER_PER_PAGE = 20
HIJACK_PICKER_COLUMNS = 5
HIJACK_PICKER_TIMEOUT = 180.0
HIJACK_CHANNEL_TYPES = (
    discord.ChannelType.text,
    discord.ChannelType.news,
    discord.ChannelType.voice,
    discord.ChannelType.stage_voice,
    discord.ChannelType.forum,
    discord.ChannelType.media,
)


def owner_only():
    """Only the application owner (and anyone listed in OWNER_IDS) may pass."""

    async def predicate(interaction: discord.Interaction) -> bool:
        if interaction.user.id in config.OWNER_IDS:
            return True
        if await interaction.client.is_owner(interaction.user):
            return True
        raise app_commands.CheckFailure("🔒 Only the bot owner can use these commands.")

    return app_commands.check(predicate)


async def allows_owner(interaction: discord.Interaction) -> bool:
    """Owner gate for the role commands, kept inline so denials can be logged."""
    if interaction.user.id in config.OWNER_IDS:
        return True
    return await interaction.client.is_owner(interaction.user)


def bot_can_manage_roles(interaction: discord.Interaction) -> bool:
    perms = interaction.app_permissions
    return bool(perms.administrator or perms.manage_roles)


def parse_role_permissions(text: str) -> discord.Permissions | None:
    """Turn 'manage_roles send_messages' into Permissions; None when a name is unknown."""
    flags = discord.Permissions.none()
    for part in text.replace(",", " ").split():
        name = part.lower().replace("-", "_").replace(" ", "_")
        if name not in discord.Permissions.VALID_FLAGS:
            return None
        setattr(flags, name, True)
    return flags


def describe_permissions(flags: discord.Permissions) -> str:
    names = [name for name, value in flags if value]
    return ", ".join(names) if names else "none"


def parse_role_position(text: str) -> str | int | None:
    """Accept '1'..'N' or 'top'; None when the text isn't a position."""
    cleaned = text.strip().lower()
    if cleaned == "top":
        return "top"
    if cleaned.isdigit() and int(cleaned) >= 1:
        return int(cleaned)
    return None


def role_position_target(parsed: str | int, guild: discord.Guild) -> int | None:
    """Turn a parsed position into a concrete slot; None when out of range.

    'top' means the very top of the role list. Discord may still cap the result
    below that when the bot's own top role is in the way, so callers should
    report the position place_role() actually got.
    """
    top = len(guild.roles) - 1
    if parsed == "top":
        return top
    if 1 <= parsed <= top:
        return parsed
    return None


async def place_role(guild: discord.Guild, role: discord.Role, target: int) -> int:
    """Put a role at an absolute slot and return the position Discord granted.

    Role.edit(position=...) rebuilds the whole reorder from the cached role list,
    which can silently do nothing when the cache is stale; edit_role_positions
    sends a single absolute position instead. The granted position can be lower
    than the requested one when the bot's own top role is in the way.
    """
    updated = await guild.edit_role_positions({role: target})
    for changed in updated:
        if changed.id == role.id:
            return changed.position
    return role.position


def unique_permission_names() -> tuple[str, ...]:
    """Every role permission exactly once.

    Discord ships modern aliases (view_channel for read_messages and friends)
    that share a bit with the original name, so only one name per bit survives.
    """
    by_bit: dict[int, str] = {}
    for name, bit in discord.Permissions.VALID_FLAGS.items():
        by_bit[bit] = name
    return tuple(sorted(by_bit.values()))


ROLE_PERMISSIONS = unique_permission_names()
PERMISSIONS_PER_PAGE = 20
PERMISSIONS_PER_ROW = 5
NAV_ROW = 4
TARGET_TAB_ROW = NAV_ROW - 1

GUILD_ONLY_PERMISSIONS = frozenset(
    {
        "administrator",
        "ban_members",
        "change_nickname",
        "create_events",
        "create_expressions",
        "kick_members",
        "manage_emojis",
        "manage_emojis_and_stickers",
        "manage_events",
        "manage_expressions",
        "manage_guild",
        "manage_nicknames",
        "moderate_members",
        "view_audit_log",
        "view_creator_monetization_analytics",
        "view_guild_insights",
    }
)
CHANNEL_PERMISSIONS = tuple(
    name for name in ROLE_PERMISSIONS if name not in GUILD_ONLY_PERMISSIONS
)

ROLE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("mentionable", "Allow everyone to mention this role"),
    ("hoist", "Display separately from online members"),
)


def permission_label(flag: str) -> str:
    return flag.replace("_", " ").title()


def bot_grantable_permissions(guild: discord.Guild) -> discord.Permissions:
    """What this bot is allowed to hand out; Administrator means all of them."""
    me = guild.me
    if me is None:
        return discord.Permissions.none()
    if me.guild_permissions.administrator:
        return discord.Permissions.all()
    return discord.Permissions(me.guild_permissions.value)


def bot_outranks(guild: discord.Guild, role: discord.Role) -> bool:
    """A bot can only touch roles sitting below its own top role."""
    me = guild.me
    return me is None or me.top_role.position > role.position


class PermissionButton(discord.ui.Button):
    """One permission: green when granted, red when missing, gray when untouchable."""

    def __init__(self, *, flag: str, granted: bool, editable: bool, row: int) -> None:
        label = permission_label(flag)
        if granted and not editable:
            label += " ✓"
        if not editable:
            style = discord.ButtonStyle.secondary
        elif granted:
            style = discord.ButtonStyle.success
        else:
            style = discord.ButtonStyle.danger
        super().__init__(label=label, style=style, disabled=not editable, row=row)
        self.flag = flag

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.view.toggle_permission(self.flag, interaction)


class RoleOptionButton(discord.ui.Button):
    """A role-wide toggle (mentioning, hoisting) living on the last page."""

    def __init__(self, *, option: str, text: str, enabled: bool, row: int) -> None:
        super().__init__(
            label=text,
            style=discord.ButtonStyle.success if enabled else discord.ButtonStyle.danger,
            row=row,
        )
        self.option = option

    async def callback(self, interaction: discord.Interaction) -> None:
        editor: RolePermissionEditor = self.view
        await editor.toggle_option(self.option, interaction)


class PageButton(discord.ui.Button):
    """Steps through the permission pages; gray and dead at either end."""

    def __init__(self, *, delta: int, enabled: bool) -> None:
        super().__init__(
            label="◀ Last page" if delta < 0 else "Next page ▶",
            style=discord.ButtonStyle.success if enabled else discord.ButtonStyle.secondary,
            disabled=not enabled,
            row=NAV_ROW,
        )
        self.delta = delta

    async def callback(self, interaction: discord.Interaction) -> None:
        editor: RolePermissionEditor = self.view
        editor.page = max(0, min(editor.page_count - 1, editor.page + self.delta))
        editor.error = None
        editor.rebuild()
        await interaction.response.edit_message(embed=editor.build_embed(), view=editor)


class RolePermissionEditor(discord.ui.View):
    """Ephemeral button panel that rewrites one role's permissions as you click."""

    def __init__(
        self,
        *,
        role: discord.Role,
        owner_id: int,
        grantable: discord.Permissions,
        timeout: float = 180.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.role = role
        self.owner_id = owner_id
        self.grantable = grantable
        self.flags = discord.Permissions(role.permissions.value)
        self.options = {option: bool(getattr(role, option)) for option, _text in ROLE_OPTIONS}
        self.page = 0
        self.error: str | None = None
        self.message: discord.Message | None = None
        self.rebuild()

    @property
    def page_count(self) -> int:
        return -(-len(ROLE_PERMISSIONS) // PERMISSIONS_PER_PAGE)

    @property
    def granted_count(self) -> int:
        return sum(1 for flag in ROLE_PERMISSIONS if getattr(self.flags, flag))

    def rebuild(self) -> None:
        start = self.page * PERMISSIONS_PER_PAGE
        page_flags = ROLE_PERMISSIONS[start : start + PERMISSIONS_PER_PAGE]
        self.clear_items()
        for offset, flag in enumerate(page_flags):
            self.add_item(
                PermissionButton(
                    flag=flag,
                    granted=bool(getattr(self.flags, flag)),
                    editable=bool(getattr(self.grantable, flag)),
                    row=offset // PERMISSIONS_PER_ROW,
                )
            )
        if self.page == self.page_count - 1:
            rows_used = -(-len(page_flags) // PERMISSIONS_PER_ROW)
            row = NAV_ROW - 1 if rows_used <= NAV_ROW - 1 else NAV_ROW
            for option, text in ROLE_OPTIONS:
                self.add_item(
                    RoleOptionButton(option=option, text=text, enabled=self.options[option], row=row)
                )
        self.add_item(PageButton(delta=-1, enabled=self.page > 0))
        self.add_item(PageButton(delta=1, enabled=self.page < self.page_count - 1))

    def build_embed(self) -> discord.Embed:
        description = (
            f"Now editing **{self.role.name}**\n\n"
            "🟢 granted · 🔴 not granted · ⬜ I can't change these"
        )
        if self.error:
            description += f"\n\n❌ {self.error}"
        embed = base_embed("Edit role permissions", description)
        embed.set_footer(
            text=(
                f"Page {self.page + 1} of {self.page_count} · "
                f"{self.granted_count}/{len(ROLE_PERMISSIONS)} granted"
            )
        )
        return embed

    async def toggle_permission(self, flag: str, interaction: discord.Interaction) -> None:
        """Flip one permission on the role and repaint the panel."""
        label = permission_label(flag)
        was = bool(getattr(self.flags, flag))
        setattr(self.flags, flag, not was)
        try:
            updated = await self.role.edit(permissions=self.flags)
        except discord.HTTPException:
            setattr(self.flags, flag, was)
            self.error = f"Couldn't update **{label}** - I don't have permission to change that role."
        else:
            self.role = updated
            self.flags = discord.Permissions(updated.permissions.value)
            self.error = None
        self.rebuild()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    async def toggle_option(self, option: str, interaction: discord.Interaction) -> None:
        """Flip one role-wide toggle (mentioning, hoisting) and repaint the panel."""
        label = dict(ROLE_OPTIONS)[option]
        was = self.options[option]
        self.options[option] = not was
        try:
            updated = await self.role.edit(**{option: not was})
        except discord.HTTPException:
            self.options[option] = was
            self.error = f"Couldn't update **{label}** - I don't have permission to change that role."
        else:
            self.role = updated
            self.options[option] = bool(getattr(updated, option))
            self.error = None
        self.rebuild()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        if interaction.user.id == self.owner_id:
            return True
        await interaction.response.send_message(
            "Only the person who ran `/edit-role` can use these buttons.", ephemeral=True
        )
        return False

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True
        if self.message is None:
            return
        try:
            await self.message.edit(view=self)
        except discord.HTTPException:
            pass


CHANNEL_PANEL_TIMEOUT = 180.0
APPLY_DELAY = 0.5
CHANNEL_SELECT_TYPES: tuple[discord.ChannelType, ...] = (
    discord.ChannelType.text,
    discord.ChannelType.news,
    discord.ChannelType.voice,
    discord.ChannelType.stage_voice,
    discord.ChannelType.category,
    discord.ChannelType.forum,
    discord.ChannelType.media,
)


def next_overwrite_state(state: bool | None) -> bool | None:
    """Cycle one flag through inherit -> allow -> deny -> inherit."""
    if state is None:
        return True
    return False if state else None


CHANNEL_LABEL_PREFIXES: dict[discord.ChannelType, str] = {
    discord.ChannelType.text: "#",
    discord.ChannelType.news: "#",
    discord.ChannelType.voice: "\N{SPEAKER WITH THREE SOUND WAVES} ",
    discord.ChannelType.stage_voice: "\N{MICROPHONE} ",
    discord.ChannelType.category: "\N{OPEN FILE FOLDER} ",
    discord.ChannelType.forum: "\N{SPEECH BALLOON} ",
    discord.ChannelType.media: "\N{FRAME WITH PICTURE} ",
}


def channel_label(channel) -> str:
    """A button-sized label that still tells a category from a channel with the same name."""
    name = channel.name
    if len(name) > 76:
        name = name[:75] + "…"
    return f"{CHANNEL_LABEL_PREFIXES.get(channel.type, '')}{name}"


class ChannelButton(discord.ui.Button):
    """Step one: toggle one channel from the bot's own list, seen or not."""

    def __init__(self, *, channel, selected: bool, row: int) -> None:
        super().__init__(
            label=channel_label(channel),
            style=discord.ButtonStyle.success if selected else discord.ButtonStyle.secondary,
            row=row,
        )
        self.channel = channel

    async def callback(self, interaction: discord.Interaction) -> None:
        panel: ChannelPermissionEditor = self.view
        await panel.toggle_channel(self.channel, interaction)


class NextChannelsButton(discord.ui.Button):
    """Locks every picked channel in and opens the target list."""

    def __init__(self) -> None:
        super().__init__(label="Next", style=discord.ButtonStyle.success, row=NAV_ROW)

    async def callback(self, interaction: discord.Interaction) -> None:
        panel: ChannelPermissionEditor = self.view
        await panel.confirm_channels(interaction)


class TabButton(discord.ui.Button):
    """Swaps the step-two list between roles and members."""

    def __init__(self, *, tab: str, active: bool, row: int = NAV_ROW) -> None:
        super().__init__(
            label="Roles" if tab == "roles" else "Users",
            style=discord.ButtonStyle.primary if active else discord.ButtonStyle.secondary,
            row=row,
        )
        self.tab = tab

    async def callback(self, interaction: discord.Interaction) -> None:
        panel: ChannelPermissionEditor = self.view
        await panel.switch_tab(self.tab, interaction)


class ChannelUserSelect(discord.ui.UserSelect):
    """Step two, second half: Discord's own member search, no intents involved."""

    def __init__(self) -> None:
        super().__init__(
            placeholder="Search for a user to configure...",
            min_values=1,
            max_values=1,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        panel: ChannelPermissionEditor = self.view
        await panel.add_users(list(self.values), interaction)


class TargetToggleButton(discord.ui.Button):
    """One role or member: green while it is queued for the rewrite."""

    def __init__(self, *, target, label: str, selected: bool, row: int) -> None:
        if len(label) > 76:
            label = label[:75] + "…"
        super().__init__(
            label=label,
            style=discord.ButtonStyle.success if selected else discord.ButtonStyle.secondary,
            row=row,
        )
        self.target = target
        self.selected = selected

    async def callback(self, interaction: discord.Interaction) -> None:
        panel: ChannelPermissionEditor = self.view
        await panel.toggle_target(self.target, interaction)


class ConfirmTargetsButton(discord.ui.Button):
    """Locks the queued roles/users in and opens the permission grid."""

    def __init__(self) -> None:
        super().__init__(label="Confirm", style=discord.ButtonStyle.success, row=NAV_ROW)

    async def callback(self, interaction: discord.Interaction) -> None:
        panel: ChannelPermissionEditor = self.view
        await panel.confirm_targets(interaction)


class ChannelPermissionButton(discord.ui.Button):
    """One overwrite flag: green granted, red ungranted, white when it can't be changed."""

    def __init__(self, *, flag: str, state: bool | None, editable: bool, row: int) -> None:
        label = permission_label(flag)
        if state is True:
            label += " ✓"
        elif state is False:
            label += " ✗"
        style = (
            discord.ButtonStyle.secondary
            if not editable
            else discord.ButtonStyle.success
            if state is True
            else discord.ButtonStyle.danger
        )
        super().__init__(label=label, style=style, row=row)
        self.flag = flag

    async def callback(self, interaction: discord.Interaction) -> None:
        panel: ChannelPermissionEditor = self.view
        await panel.toggle_permission(self.flag, interaction)


class FinishButton(discord.ui.Button):
    """Holds every click back until the owner asks for the writes."""

    def __init__(self) -> None:
        super().__init__(label="Finish", style=discord.ButtonStyle.success, row=NAV_ROW)

    async def callback(self, interaction: discord.Interaction) -> None:
        panel: ChannelPermissionEditor = self.view
        await panel.apply_permissions(interaction)


class MoreTargetsButton(discord.ui.Button):
    """Runs the cycle again for more roles/users on the chosen channels."""

    def __init__(self) -> None:
        super().__init__(label="More", style=discord.ButtonStyle.primary, row=0)

    async def callback(self, interaction: discord.Interaction) -> None:
        panel: ChannelPermissionEditor = self.view
        await panel.open_targets(interaction)


class ChangeChannelButton(discord.ui.Button):
    """Back to step one without closing the panel."""

    def __init__(self, *, row: int = 0) -> None:
        super().__init__(label="Change channel", style=discord.ButtonStyle.secondary, row=row)

    async def callback(self, interaction: discord.Interaction) -> None:
        panel: ChannelPermissionEditor = self.view
        await panel.open_channel(interaction)


class ChannelPermissionEditor(discord.ui.View):
    """Ephemeral wizard: queue channels, queue roles/users, rewrite their overwrites."""

    def __init__(
        self,
        *,
        guild: discord.Guild,
        owner_id: int,
        grantable: discord.Permissions,
        timeout: float = CHANNEL_PANEL_TIMEOUT,
    ) -> None:
        super().__init__(timeout=timeout)
        self.guild = guild
        self.owner_id = owner_id
        self.grantable = grantable
        self.picked_channels: list = []
        self.tab = "roles"
        self.picked_roles: list[discord.Role] = []
        self.picked_users: list = []
        self.seed: dict[str, bool | None] | None = None
        self.rules: dict[str, bool | None] | None = None
        self.page = 0
        self.error: str | None = None
        self.result: str | None = None
        self.failed = False
        self.message: discord.Message | None = None
        self.stage = "channel"
        self.rebuild()

    @property
    def channel(self):
        """The channel the grid mirrors - the first one that was picked."""
        return self.picked_channels[0] if self.picked_channels else None

    @property
    def targets(self) -> list:
        return [*self.picked_roles, *self.picked_users]

    @property
    def unit_label(self) -> str:
        return "roles/users" if len(self.picked_channels) <= 1 else "channel targets"

    @property
    def scope_word(self) -> str:
        return "on" if len(self.picked_channels) <= 1 else "across"

    def channel_line(self) -> str:
        """Every picked channel, bold, for the embeds."""
        names = [f"**#{channel.name}**" for channel in self.picked_channels]
        if len(names) > 4:
            return f"**{len(names)} channels**"
        return ", ".join(names)

    @property
    def channel_list(self) -> list:
        """Every channel the bot can reach, ordered the way Discord lays them out."""
        channels = [
            channel
            for channel in self.guild.channels
            if channel.type in CHANNEL_SELECT_TYPES
        ]
        category_positions = {
            channel.id: channel.position
            for channel in channels
            if channel.type == discord.ChannelType.category
        }

        def order(channel):
            position = channel.position
            child = 0
            if channel.category_id:
                position = category_positions.get(channel.category_id, channel.position)
                child = 1
            return (position, child, channel.position, channel.name.lower())

        return sorted(channels, key=order)

    @property
    def tab_items(self) -> list:
        if self.tab == "roles":
            return list(self.guild.roles)
        return list(self.picked_users)

    @property
    def items_per_page(self) -> int:
        if self.stage == "targets":
            rows = 2 if self.tab == "users" else 3
            return rows * PERMISSIONS_PER_ROW
        return PERMISSIONS_PER_PAGE

    @property
    def page_count(self) -> int:
        if self.stage == "channel":
            count = len(self.channel_list)
        elif self.stage == "targets":
            count = len(self.tab_items)
        else:
            count = len(CHANNEL_PERMISSIONS)
        return max(1, -(-count // self.items_per_page))

    @property
    def changed_flags(self) -> list[str]:
        """The flags the owner has moved away from the state the grid started in."""
        seed = self.seed or {}
        rules = self.rules or {}
        return [flag for flag in CHANNEL_PERMISSIONS if rules.get(flag) != seed.get(flag)]

    @property
    def tally(self) -> tuple[int, int, int]:
        rules = self.rules or {}
        allowed = sum(1 for flag in CHANNEL_PERMISSIONS if rules.get(flag) is True)
        denied = sum(1 for flag in CHANNEL_PERMISSIONS if rules.get(flag) is False)
        inherited = sum(1 for flag in CHANNEL_PERMISSIONS if rules.get(flag) is None)
        return allowed, denied, inherited

    def rebuild(self) -> None:
        self.clear_items()
        if self.page > self.page_count - 1:
            self.page = max(0, self.page_count - 1)
        if self.stage == "channel":
            page = self.page * PERMISSIONS_PER_PAGE
            for offset, channel in enumerate(self.channel_list[page : page + PERMISSIONS_PER_PAGE]):
                self.add_item(
                    ChannelButton(
                        channel=channel,
                        selected=any(picked.id == channel.id for picked in self.picked_channels),
                        row=offset // PERMISSIONS_PER_ROW,
                    )
                )
            self.add_item(PageButton(delta=-1, enabled=self.page > 0))
            self.add_item(PageButton(delta=1, enabled=self.page < self.page_count - 1))
            self.add_item(NextChannelsButton())
        elif self.stage == "targets":
            page = self.page * self.items_per_page
            items = self.tab_items[page : page + self.items_per_page]
            picked = self.picked_roles if self.tab == "roles" else self.picked_users
            if self.tab == "users":
                self.add_item(ChannelUserSelect())
            for offset, item in enumerate(items):
                self.add_item(
                    TargetToggleButton(
                        target=item,
                        label=item.name if self.tab == "roles" else item.display_name,
                        selected=any(queued.id == item.id for queued in picked),
                        row=offset // PERMISSIONS_PER_ROW + (1 if self.tab == "users" else 0),
                    )
                )
            self.add_item(TabButton(tab="roles", active=self.tab == "roles", row=TARGET_TAB_ROW))
            self.add_item(TabButton(tab="users", active=self.tab == "users", row=TARGET_TAB_ROW))
            self.add_item(ChangeChannelButton(row=TARGET_TAB_ROW))
            self.add_item(PageButton(delta=-1, enabled=self.page > 0))
            self.add_item(PageButton(delta=1, enabled=self.page < self.page_count - 1))
            self.add_item(ConfirmTargetsButton())
        elif self.stage == "grid":
            start = self.page * PERMISSIONS_PER_PAGE
            page_flags = CHANNEL_PERMISSIONS[start : start + PERMISSIONS_PER_PAGE]
            for offset, flag in enumerate(page_flags):
                self.add_item(
                    ChannelPermissionButton(
                        flag=flag,
                        state=(self.rules or {}).get(flag),
                        editable=bool(getattr(self.grantable, flag)),
                        row=offset // PERMISSIONS_PER_ROW,
                    )
                )
            self.add_item(PageButton(delta=-1, enabled=self.page > 0))
            self.add_item(PageButton(delta=1, enabled=self.page < self.page_count - 1))
            self.add_item(FinishButton())
        else:
            self.add_item(MoreTargetsButton())
            self.add_item(ChangeChannelButton())

    def build_embed(self, status: str | None = None) -> discord.Embed:
        if status is not None:
            return base_embed(
                "Applying channel permissions",
                f"{self.channel_line()}\n\n⏳ {status}",
            )
        if self.stage == "channel":
            description = (
                "What channel would you like to edit? Click as many as you want, "
                "then press **Next**."
            )
            footer = f"Page {self.page + 1} of {self.page_count} · {len(self.channel_list)} channels"
            if self.picked_channels:
                footer += f" · {len(self.picked_channels)} selected"
        elif self.stage == "targets":
            queued = ", ".join(target.mention for target in self.targets) or "nothing yet"
            if self.tab == "roles":
                how = "Click a role below to queue it."
            else:
                how = (
                    "Use the search box to queue anyone in the server - "
                    "queued users show up as green buttons you can click to remove."
                )
            description = (
                f"{self.channel_line()}\n\n{how}\n\nQueued: {queued}"
            )
            footer = (
                f"{self.tab.title()} · Page {self.page + 1} of {self.page_count} · "
                f"{len(self.targets)} queued"
            )
        elif self.stage == "grid":
            targets = self.targets
            who = targets[0].mention if len(targets) == 1 else f"**{len(targets)}** roles/users"
            description = (
                f"What do you want to allow {who} to do in {self.channel_line()}?\n\n"
                "🟢 granted · 🔴 not granted (✗ denied · no mark inherited) · "
                "⬜ I can't change these"
            )
            if len(self.picked_channels) > 1:
                description += (
                    f"\n\nStarting from **#{self.picked_channels[0].name}** - "
                    "flags you leave alone keep each channel's own value."
                )
            allowed, denied, inherited = self.tally
            footer = (
                f"Page {self.page + 1} of {self.page_count} · {allowed} allowed · "
                f"{denied} denied · {inherited} inherited"
            )
        else:
            return base_embed(
                "Channel permissions",
                self.result or "",
                RED if self.failed else GREEN,
            )
        if self.error:
            description += f"\n\n❌ {self.error}"
        embed = base_embed("Channel permissions", description)
        embed.set_footer(text=footer)
        return embed

    async def paint(self, interaction: discord.Interaction, embed: discord.Embed) -> None:
        """The first repaint answers the click, later ones re-edit the panel message."""
        if not interaction.response.is_done():
            await interaction.response.edit_message(embed=embed, view=self)
        elif self.message is not None:
            await self.message.edit(embed=embed, view=self)

    async def repaint(self, interaction: discord.Interaction) -> None:
        self.rebuild()
        await self.paint(interaction, self.build_embed())

    async def toggle_channel(self, channel, interaction: discord.Interaction) -> None:
        if any(picked.id == channel.id for picked in self.picked_channels):
            self.picked_channels = [
                picked for picked in self.picked_channels if picked.id != channel.id
            ]
        else:
            self.picked_channels = [*self.picked_channels, channel]
        self.error = None
        await self.repaint(interaction)

    async def confirm_channels(self, interaction: discord.Interaction) -> None:
        if not self.picked_channels:
            self.error = "Pick at least one channel first."
            await self.repaint(interaction)
            return
        self.stage = "targets"
        self.page = 0
        self.error = None
        await self.repaint(interaction)

    async def switch_tab(self, tab: str, interaction: discord.Interaction) -> None:
        self.tab = tab
        self.page = 0
        self.error = None
        await self.repaint(interaction)

    async def add_users(self, users: list, interaction: discord.Interaction) -> None:
        for user in users:
            if not any(queued.id == user.id for queued in self.picked_users):
                self.picked_users.append(user)
        if users and self.picked_users:
            self.page = (len(self.picked_users) - 1) // self.items_per_page
        self.error = None
        await self.repaint(interaction)

    async def toggle_target(self, target, interaction: discord.Interaction) -> None:
        picked = self.picked_roles if self.tab == "roles" else self.picked_users
        if any(queued.id == target.id for queued in picked):
            picked = [queued for queued in picked if queued.id != target.id]
        else:
            picked = [*picked, target]
        if self.tab == "roles":
            self.picked_roles = picked
        else:
            self.picked_users = picked
        self.error = None
        await self.repaint(interaction)

    async def confirm_targets(self, interaction: discord.Interaction) -> None:
        if not self.picked_roles and not self.picked_users:
            self.error = "Pick at least one role or user first."
            await self.repaint(interaction)
            return
        if not self.picked_channels:
            self.error = "Pick at least one channel first."
            await self.repaint(interaction)
            return
        for role in self.picked_roles:
            if not bot_outranks(self.guild, role):
                self.error = f"I can't edit **{role.name}** - my top role has to sit above it."
                await self.repaint(interaction)
                return
        self.seed = self.read_rules(self.targets[0])
        self.rules = dict(self.seed)
        self.stage = "grid"
        self.page = 0
        self.error = None
        await self.repaint(interaction)

    def read_rules(self, target) -> dict[str, bool | None]:
        overwrite = self.channel.overwrites_for(target)
        return {flag: getattr(overwrite, flag) for flag in CHANNEL_PERMISSIONS}

    async def toggle_permission(self, flag: str, interaction: discord.Interaction) -> None:
        """Flip one flag in the pending rules; nothing reaches Discord until Finish."""
        if not getattr(self.grantable, flag):
            self.error = (
                f"I can't change **{permission_label(flag)}** - I don't have that permission."
            )
            await self.repaint(interaction)
            return
        self.rules[flag] = next_overwrite_state(self.rules.get(flag))
        self.error = None
        await self.repaint(interaction)

    def planned_writes(self) -> list[tuple[object, object, list[str]]]:
        """The flags each channel/target pair is missing, leaving everything else alone."""
        changed = set(self.changed_flags)
        rules = self.rules or {}
        plan = []
        for channel in self.picked_channels:
            for target in self.targets:
                current = channel.overwrites_for(target)
                flags = [
                    flag
                    for flag in CHANNEL_PERMISSIONS
                    if flag in changed and getattr(current, flag) != rules.get(flag)
                ]
                plan.append((channel, target, flags))
        return plan

    def progress_text(self, done_targets: int, total: int, done: int, planned: int) -> str:
        return (
            f"{done_targets}/{total} {self.unit_label} finished, "
            f"{done}/{planned} permissions done"
        )

    def describe_result(self, total: int, done: int, planned: int, failures: list) -> str:
        updated = total - len(failures)
        if planned == 0:
            text = f"Nothing to change - {self.channel_line()} already matches every target."
        else:
            text = (
                f"Applied **{done}/{planned}** permissions to **{updated}/{total}** "
                f"{self.unit_label} {self.scope_word} {self.channel_line()}."
            )
        if failures:
            missed = ", ".join(
                f"{target.mention} in #{channel.name}"
                if len(self.picked_channels) > 1
                else target.mention
                for channel, target in failures
            )
            text += f"\n\n❌ Couldn't update: {missed}"
        return text

    async def apply_permissions(self, interaction: discord.Interaction) -> None:
        plan = self.planned_writes()
        total = len(plan)
        planned = sum(len(flags) for _channel, _target, flags in plan)
        done = 0
        await self.paint(
            interaction, self.build_embed(self.progress_text(0, total, 0, planned))
        )
        failures = []
        if planned:
            for index, (channel, target, flags) in enumerate(plan, 1):
                painted = False
                if flags:
                    working = channel.overwrites_for(target)
                    for flag in flags:
                        setattr(working, flag, (self.rules or {}).get(flag))
                        allow, deny = working.pair()
                        try:
                            await channel.set_permissions(
                                target,
                                overwrite=discord.PermissionOverwrite.from_pair(allow, deny),
                            )
                        except discord.HTTPException:
                            failures.append((channel, target))
                            break
                        done += 1
                        painted = True
                        await self.paint(
                            interaction,
                            self.build_embed(self.progress_text(index, total, done, planned)),
                        )
                        await asyncio.sleep(APPLY_DELAY)
                if not painted:
                    await self.paint(
                        interaction,
                        self.build_embed(self.progress_text(index, total, done, planned)),
                    )
        self.stage = "done"
        self.failed = bool(failures)
        self.result = self.describe_result(total, done, planned, failures)
        self.rebuild()
        await self.paint(interaction, self.build_embed())
        log.info(
            "EDIT-CHANNEL apply by %s: allowed=True targets=%s channels=%s message=%s",
            interaction.user,
            total,
            len(self.picked_channels),
            self.result.replace("\n", " "),
        )

    async def open_targets(self, interaction: discord.Interaction) -> None:
        self.stage = "targets"
        self.page = 0
        self.error = None
        await self.repaint(interaction)

    async def open_channel(self, interaction: discord.Interaction) -> None:
        self.stage = "channel"
        self.page = 0
        self.error = None
        await self.repaint(interaction)

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        if interaction.user.id == self.owner_id:
            return True
        await interaction.response.send_message(
            "Only the person who ran `/edit-channel` can use these buttons.", ephemeral=True
        )
        return False

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True
        if self.message is None:
            return
        try:
            await self.message.edit(view=self)
        except discord.HTTPException:
            pass


def bytes_text(amount: int) -> str:
    """A file or disk size in the biggest unit that still reads well."""
    value = float(amount)
    unit = "B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024:
            break
        value /= 1024
    return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"


def check_embed(result: dict[str, Any]) -> discord.Embed:
    """The check's embed - every step still running reads as 'testing...'."""
    lines = []
    for label, key in (("Write", "write_ms"), ("Read", "read_ms"), ("Delete", "delete_ms")):
        value = result[key]
        if value is None:
            lines.append(f"**{label}** - testing...")
        else:
            lines.append(f"**{label}** - `{value:.2f} ms` per row ({result['rounds']} rows)")
    if result["delete_ms"] is None:
        return base_embed("🧪 Database check", "\n".join(lines))

    lines.append(
        "**Round trip** - every value came back intact"
        if result["round_trip"]
        else "**Round trip** - ❌ a value came back wrong"
    )
    lines.append(
        "**Cleanup** - every probe row deleted"
        if result["cleared"]
        else "**Cleanup** - ❌ probe rows are still in the table"
    )
    healthy = bool(result["round_trip"]) and bool(result["cleared"])
    title = "🧪 Database check" if healthy else "⚠️ Database check"
    return base_embed(title, "\n".join(lines), GREEN if healthy else RED)


def hijack_channels(guild) -> list:
    """Text-like channels in a server, ordered the way Discord lays them out."""
    channels = [channel for channel in guild.channels if channel.type in HIJACK_CHANNEL_TYPES]
    return sorted(channels, key=lambda channel: (channel.position, channel.name.lower()))


class HijackChannelButton(discord.ui.Button):
    """One destination channel: clicking it posts the hijacked message there."""

    def __init__(self, *, channel, row: int) -> None:
        super().__init__(label=channel_label(channel), style=discord.ButtonStyle.secondary, row=row)
        self.channel = channel

    async def callback(self, interaction: discord.Interaction) -> None:
        picker: HijackChannelPicker = self.view
        await picker.deliver(self.channel, interaction)


class HijackPageButton(discord.ui.Button):
    def __init__(self, *, delta: int, enabled: bool, row: int) -> None:
        super().__init__(
            label="Previous" if delta < 0 else "Next",
            style=discord.ButtonStyle.primary,
            disabled=not enabled,
            row=row,
        )
        self.delta = delta

    async def callback(self, interaction: discord.Interaction) -> None:
        picker: HijackChannelPicker = self.view
        picker.page += self.delta
        picker.rebuild()
        await picker.paint(interaction, picker.build_embed())


class HijackCancelButton(discord.ui.Button):
    def __init__(self, row: int) -> None:
        super().__init__(label="Cancel", style=discord.ButtonStyle.danger, row=row)

    async def callback(self, interaction: discord.Interaction) -> None:
        picker: HijackChannelPicker = self.view
        await picker.cancel(interaction)


class HijackChannelPicker(discord.ui.View):
    """Ephemeral button picker: click a channel and the hijacked message lands there."""

    def __init__(
        self,
        cog,
        *,
        owner_id: int,
        channels: list,
        text: str | None,
        attachment,
        reply_target=None,
        timeout: float = HIJACK_PICKER_TIMEOUT,
    ) -> None:
        super().__init__(timeout=timeout)
        self.cog = cog
        self.owner_id = owner_id
        self.channels = channels
        self.text = text
        self.attachment = attachment
        self.reply_target = reply_target
        self.page = 0
        self.done = False
        self.message: discord.Message | None = None
        self.rebuild()

    @property
    def page_count(self) -> int:
        return max(1, -(-len(self.channels) // HIJACK_PICKER_PER_PAGE))

    def rebuild(self) -> None:
        self.clear_items()
        if self.done:
            return
        self.page = min(max(0, self.page), self.page_count - 1)
        start = self.page * HIJACK_PICKER_PER_PAGE
        for offset, channel in enumerate(self.channels[start : start + HIJACK_PICKER_PER_PAGE]):
            self.add_item(
                HijackChannelButton(channel=channel, row=offset // HIJACK_PICKER_COLUMNS)
            )
        nav_row = HIJACK_PICKER_PER_PAGE // HIJACK_PICKER_COLUMNS
        self.add_item(HijackPageButton(delta=-1, enabled=self.page > 0, row=nav_row))
        self.add_item(
            HijackPageButton(delta=1, enabled=self.page < self.page_count - 1, row=nav_row)
        )
        self.add_item(HijackCancelButton(row=nav_row))

    def build_embed(self) -> discord.Embed:
        preview = self.text or f"[attachment: {self.attachment.filename}]"
        if len(preview) > 200:
            preview = preview[:199] + "…"
        embed = base_embed(
            "📨 Hijack: pick a channel",
            f"Where should this go?\n> {preview}\n\n"
            "Click a channel below and the bot posts it there.",
        )
        embed.set_footer(
            text=f"Page {self.page + 1} of {self.page_count} · {len(self.channels)} channel(s)"
        )
        return embed

    async def paint(self, interaction: discord.Interaction, embed: discord.Embed) -> None:
        if not interaction.response.is_done():
            await interaction.response.edit_message(embed=embed, view=self)
        elif self.message is not None:
            await self.message.edit(embed=embed, view=self)

    async def deliver(self, channel, interaction: discord.Interaction) -> None:
        if self.done:
            return
        self.done = True
        await self.paint(
            interaction,
            base_embed("📨 Sending...", f"Posting your message in {channel.mention}..."),
        )
        error = await self.cog._send_hijack(
            interaction, channel, self.text, self.attachment, self.reply_target
        )
        self.rebuild()
        if error:
            embed = base_embed("❌ Hijack failed", error, RED)
        else:
            embed = base_embed("📨 Message sent", f"Posted in {channel.mention}.", GREEN)
        try:
            await interaction.edit_original_response(embed=embed, view=self)
        except discord.HTTPException:
            pass
        self.stop()

    async def cancel(self, interaction: discord.Interaction) -> None:
        if self.done:
            return
        self.done = True
        self.rebuild()
        await self.paint(
            interaction,
            base_embed("📨 Hijack cancelled", "Nothing was posted.", RED),
        )
        self.stop()

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        if interaction.user.id == self.owner_id:
            return True
        await interaction.response.send_message(
            "Only the person who ran `/hijack` can pick a channel.", ephemeral=True
        )
        return False

    async def on_timeout(self) -> None:
        if self.done:
            return
        self.done = True
        self.rebuild()
        if self.message is not None:
            try:
                await self.message.edit(
                    embed=base_embed(
                        "📨 Hijack timed out", "No channel was picked - nothing was posted.", RED
                    ),
                    view=self,
                )
            except discord.HTTPException:
                pass
        self.stop()


class Owner(commands.Cog):
    owner = app_commands.Group(
        name="owner",
        description="Bot-owner only: manage buebs, items and records",
        default_permissions=discord.Permissions(administrator=True),
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.reply_target: discord.Message | None = None

    @property
    def db(self):
        return self.bot.db

    # ---------------------------------------------------------------- database

    database = app_commands.Group(
        name="database",
        description="See how the bot's database is doing and what it sits on",
        default_permissions=discord.Permissions(administrator=True),
    )

    @database.command(name="check", description="Write, read and delete probe rows and time every step")
    async def database_check(self, interaction: discord.Interaction) -> None:
        allowed = await allows_owner(interaction)

        def report(message: str) -> None:
            log.info(
                "DATABASE-CHECK used by %s: allowed=%s message=%s",
                interaction.user,
                allowed,
                message,
            )

        if not allowed:
            message = "🔒 This is an owner only command."
            await deny(interaction, message)
            report(message)
            return

        async def show(embed: discord.Embed) -> None:
            if interaction.response.is_done():
                await interaction.edit_original_response(embed=embed)
            else:
                await send(interaction, embed, ephemeral=True)

        async def update(progress: dict[str, Any]) -> None:
            await show(check_embed(progress))

        try:
            result = await self.db.probe(on_step=update)
        except (sqlite3.Error, RuntimeError, OSError) as exc:
            message = f"The database didn't answer: {exc}"
            await show(base_embed("❌ Database check failed", message, RED))
            report(message)
            return

        report(
            f"write={result['write_ms']:.2f}ms read={result['read_ms']:.2f}ms "
            f"delete={result['delete_ms']:.2f}ms round_trip={result['round_trip']}"
        )

    @database.command(name="info", description="Show what kind of storage the database sits on")
    async def database_info(self, interaction: discord.Interaction) -> None:
        allowed = await allows_owner(interaction)

        def report(message: str) -> None:
            log.info(
                "DATABASE-INFO used by %s: allowed=%s message=%s",
                interaction.user,
                allowed,
                message,
            )

        if not allowed:
            message = "🔒 This is an owner only command."
            await deny(interaction, message)
            report(message)
            return

        location = self.db.location()
        lines = [f"**Storage** - {location['kind']}"]
        if location["drive"]:
            lines.append(f"**Drive** - `{location['drive']}`")
        lines.append(f"**File size** - {bytes_text(location['size'])}")
        if location["free"] is not None:
            lines.append(
                f"**Free on that drive** - {bytes_text(location['free'])} of {bytes_text(location['total'])}"
            )

        await send(
            interaction,
            base_embed("🗄️ Where the database lives", "\n".join(lines)),
            ephemeral=True,
        )
        report(
            f"kind={location['kind']} drive={location['drive'] or '-'} "
            f"size={bytes_text(location['size'])}"
        )

    # ---------------------------------------------------------------- control

    @owner.command(
        name="shutdown",
        description="Save and publish the economy, then stop the bot",
    )
    async def shutdown(self, interaction: discord.Interaction) -> None:
        allowed = await allows_owner(interaction)

        def report(message: str) -> None:
            log.info(
                "SHUTDOWN used by %s: allowed=%s message=%s",
                interaction.user,
                allowed,
                message,
            )

        if not allowed:
            message = "🔒 This is an owner only command."
            await deny(interaction, message)
            report(message)
            return

        await send(
            interaction,
            base_embed(
                "💾 Shutting down",
                "Saving and publishing the economy first. Wait for the bot to go offline.",
            ),
            ephemeral=True,
        )
        report("saving the economy and closing the bot")
        await self.bot.close()

    # ---------------------------------------------------------------- money

    @owner.command(name="give-money", description="Mint buebs into someone's wallet or bank")
    @app_commands.describe(user="Who receives the buebs", amount="How many", where="Which balance to fill")
    @owner_only()
    async def give_money(
        self,
        interaction: discord.Interaction,
        user: discord.User,
        amount: app_commands.Range[int, 1, MAX_AMOUNT],
        where: Literal["cash", "bank"] = "cash",
    ) -> None:
        row = await self.db.adjust(user.id, **{where: amount})
        embed = success_embed(
            "Buebs minted",
            f"Gave {coins(amount)} to {user.mention}'s **{where}**.\n"
            f"Wallet: **{row['cash']:,}** | Bank: **{row['bank']:,}**",
        )
        await send(interaction, embed, ephemeral=True)
        log.info("OWNER %s gave %s buebs (%s) to %s", interaction.user, amount, where, user)

    @owner.command(name="take-money", description="Remove buebs from someone's wallet or bank")
    @app_commands.describe(user="Who loses the buebs", amount="How many", where="Which balance to drain")
    @owner_only()
    async def take_money(
        self,
        interaction: discord.Interaction,
        user: discord.User,
        amount: app_commands.Range[int, 1, MAX_AMOUNT],
        where: Literal["cash", "bank"] = "cash",
    ) -> None:
        row = await self.db.get_user(user.id)
        removed = min(amount, row[where])
        if removed <= 0:
            await deny(interaction, f"{user.mention} has no buebs in their **{where}** to take.")
            return
        updated = await self.db.adjust(user.id, **{where: -removed})
        note = f" (they only had {coins(removed)})" if removed < amount else ""
        embed = success_embed(
            "Buebs destroyed",
            f"Took {coins(removed)} from {user.mention}'s **{where}**{note}.\n"
            f"Wallet: **{updated['cash']:,}** | Bank: **{updated['bank']:,}**",
        )
        await send(interaction, embed, ephemeral=True)
        log.info("OWNER %s took %s buebs (%s) from %s", interaction.user, removed, where, user)

    @owner.command(name="set", description="Set someone's wallet and bank to exact values")
    @app_commands.describe(user="Whose balances to overwrite", cash="New wallet balance", bank="New bank balance")
    @owner_only()
    async def set_balances(
        self,
        interaction: discord.Interaction,
        user: discord.User,
        cash: app_commands.Range[int, 0, MAX_AMOUNT] = 0,
        bank: app_commands.Range[int, 0, MAX_AMOUNT] = 0,
    ) -> None:
        await self.db.update_user(user.id, cash=cash, bank=bank)
        row = await self.db.get_user(user.id)
        embed = success_embed(
            "Balances set",
            f"{user.mention} now has {coins(row['cash'])} in their wallet and "
            f"{coins(row['bank'])} in the bank.",
        )
        await send(interaction, embed, ephemeral=True)
        log.info("OWNER %s set %s balances to cash=%s bank=%s", interaction.user, user, cash, bank)

    # ---------------------------------------------------------------- items

    @owner.command(name="give-item", description="Put an item straight into someone's inventory")
    @app_commands.describe(user="Who receives the item", item="Which item", qty="How many")
    @app_commands.choices(
        item=[app_commands.Choice(name=f"{i['emoji']} {i['name']}", value=key) for key, i in config.ITEMS.items()]
    )
    @owner_only()
    async def give_item(
        self,
        interaction: discord.Interaction,
        user: discord.User,
        item: app_commands.Choice[str],
        qty: app_commands.Range[int, 1, MAX_QTY] = 1,
    ) -> None:
        meta = config.ITEMS[item.value]
        await self.db.add_item(user.id, item.value, qty)
        total = await self.db.get_item_qty(user.id, item.value)
        embed = success_embed(
            "Item granted",
            f"Added **{qty}x {meta['emoji']} {meta['name']}** to {user.mention}'s inventory "
            f"(now **{total}**).",
        )
        await send(interaction, embed, ephemeral=True)
        log.info("OWNER %s gave %sx %s to %s", interaction.user, qty, item.value, user)

    @owner.command(name="take-item", description="Strip an item from someone's inventory")
    @app_commands.describe(user="Who loses the item", item="Which item", qty="How many")
    @app_commands.choices(
        item=[app_commands.Choice(name=f"{i['emoji']} {i['name']}", value=key) for key, i in config.ITEMS.items()]
    )
    @owner_only()
    async def take_item(
        self,
        interaction: discord.Interaction,
        user: discord.User,
        item: app_commands.Choice[str],
        qty: app_commands.Range[int, 1, MAX_QTY] = 1,
    ) -> None:
        meta = config.ITEMS[item.value]
        owned = await self.db.get_item_qty(user.id, item.value)
        removed = min(qty, owned)
        if removed <= 0:
            await deny(interaction, f"{user.mention} doesn't own a {meta['emoji']} {meta['name']}.")
            return
        await self.db.remove_item(user.id, item.value, removed)
        left = await self.db.get_item_qty(user.id, item.value)
        embed = success_embed(
            "Item removed",
            f"Removed **{removed}x {meta['emoji']} {meta['name']}** from {user.mention} "
            f"(**{left}** left).",
        )
        await send(interaction, embed, ephemeral=True)
        log.info("OWNER %s took %sx %s from %s", interaction.user, removed, item.value, user)

    # ---------------------------------------------------------------- records

    @owner.command(name="free", description="Release someone from jail")
    @app_commands.describe(user="Who walks free", clear_strikes="Also wipe their strike record")
    @owner_only()
    async def free(
        self,
        interaction: discord.Interaction,
        user: discord.User,
        clear_strikes: bool = True,
    ) -> None:
        await self.db.get_user(user.id)
        fields: dict[str, int] = {"jailed_until": 0}
        if clear_strikes:
            fields["jail_strikes"] = 0
        await self.db.update_user(user.id, **fields)
        detail = "sentence and strikes wiped" if clear_strikes else "sentence dropped, strikes kept"
        await send(
            interaction,
            success_embed("Released", f"{user.mention} is free - {detail}."),
            ephemeral=True,
        )
        log.info("OWNER %s freed %s (clear_strikes=%s)", interaction.user, user, clear_strikes)

    @owner.command(name="reset", description="Wipe someone's economy: money, items, jail and streaks")
    @app_commands.describe(user="Whose record to wipe")
    @owner_only()
    async def reset(self, interaction: discord.Interaction, user: discord.User) -> None:
        await self.db.update_user(
            user.id,
            cash=0,
            bank=0,
            streak=0,
            last_daily=0,
            last_work=0,
            last_fish=0,
            last_gamble=0,
            last_crime=0,
            last_rob=0,
            last_heist=0,
            jailed_until=0,
            jail_strikes=0,
            luck_charges=0,
            rigged_gamble=0,
            bait_charges=0,
            fish_jackpot=0,
        )
        cleared = await self.db.clear_inventory(user.id)
        await send(
            interaction,
            success_embed(
                "Record wiped",
                f"{user.mention} starts from zero: no buebs, no items "
                f"(**{cleared}** inventory slot(s) cleared), no jail time, no streaks.",
            ),
            ephemeral=True,
        )
        log.info("OWNER %s reset %s (%s items cleared)", interaction.user, user, cleared)


    @owner.command(name="reset-cooldowns", description="Clear someone's command cooldowns")
    @app_commands.describe(user="Whose cooldowns to clear")
    @owner_only()
    async def reset_cooldowns(self, interaction: discord.Interaction, user: discord.User) -> None:
        await self.db.get_user(user.id)
        await self.db.update_user(
            user.id,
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
                "Cooldowns cleared",
                f"{user.mention} can `/daily`, `/work`, `/fish`, `/crime`, `/rob` and `/heist` "
                f"again right now.",
            ),
            ephemeral=True,
        )
        log.info("OWNER %s reset cooldowns for %s", interaction.user, user)

    # ---------------------------------------------------------------- roles

    @app_commands.command(name="give-role", description="Give or take away a user's role (bot owner only)")
    @app_commands.describe(
        user="Who to modify",
        role="The role to add or remove",
        action="Add the role or take it away",
    )
    @app_commands.default_permissions(administrator=True)
    async def give_role(
        self,
        interaction: discord.Interaction,
        user: discord.User,
        role: discord.Role,
        action: Literal["add", "remove"] = "add",
    ) -> None:
        allowed = interaction.user.id in config.OWNER_IDS or await interaction.client.is_owner(interaction.user)

        def report(message: str) -> None:
            log.info(
                "GIVE-ROLE used by %s: allowed=%s target=%s role=%s action=%s message=%s",
                interaction.user,
                allowed,
                user,
                role,
                action,
                message,
            )

        if not allowed:
            message = "🔒 This is an owner only command."
            await deny(interaction, message)
            report(message)
            return

        perms = interaction.app_permissions
        if not (perms.administrator or perms.manage_roles):
            message = "I need **Administrator** or **Manage Roles** to change roles."
            await deny(interaction, message)
            report(message)
            return

        guild = interaction.guild
        member = user if isinstance(user, discord.Member) else None
        if member is None and guild is not None:
            member = guild.get_member(user.id)
        if member is None and guild is not None:
            try:
                member = await guild.fetch_member(user.id)
            except discord.HTTPException:
                member = None
        if member is None:
            message = f"{user.mention} isn't in this server."
            await deny(interaction, message)
            report(message)
            return

        try:
            if action == "add":
                await member.add_roles(role)
            else:
                await member.remove_roles(role)
        except discord.HTTPException:
            message = f"Couldn't {action} **{role.name}** - my top role may be too low."
            await deny(interaction, message)
            report(message)
            return

        if action == "add":
            title = "Role given"
            message = f"Gave **{role.name}** to {user.mention}."
        else:
            title = "Role removed"
            message = f"Removed **{role.name}** from {user.mention}."
        await send(interaction, success_embed(title, message), ephemeral=True)
        report(message)

    @app_commands.command(name="make-role", description="Create a role (bot owner only)")
    @app_commands.describe(
        name="Role name",
        permissions="Space or comma separated permission names, e.g. 'manage_roles send_messages'",
        position='Position in the role list: "1" is the bottom, "top" is the top',
    )
    @app_commands.default_permissions(administrator=True)
    async def make_role(
        self,
        interaction: discord.Interaction,
        name: str,
        permissions: str | None = None,
        position: str | None = None,
    ) -> None:
        allowed = await allows_owner(interaction)

        def report(message: str) -> None:
            log.info(
                "MAKE-ROLE used by %s: allowed=%s name=%s permissions=%s position=%s message=%s",
                interaction.user,
                allowed,
                name,
                permissions or "none",
                position or "none",
                message,
            )

        if not allowed:
            message = "🔒 This is an owner only command."
            await deny(interaction, message)
            report(message)
            return

        if interaction.guild is None:
            message = "This command only works inside a server."
            await deny(interaction, message)
            report(message)
            return

        if not bot_can_manage_roles(interaction):
            message = "I need **Administrator** or **Manage Roles** to create roles."
            await deny(interaction, message)
            report(message)
            return

        flags = discord.Permissions.none()
        if permissions:
            parsed = parse_role_permissions(permissions)
            if parsed is None:
                message = f"Unknown permission in `{permissions}` - check the name and try again."
                await deny(interaction, message)
                report(message)
                return
            flags = parsed

        target_text = None
        if position:
            target_text = parse_role_position(position)
            if target_text is None:
                message = f'Unknown position `{position}` - use "1" for the bottom or "top" for the top.'
                await deny(interaction, message)
                report(message)
                return

        try:
            role = await interaction.guild.create_role(name=name, permissions=flags)
        except discord.HTTPException:
            message = "I couldn't create that role."
            await deny(interaction, message)
            report(message)
            return

        placed_at = role.position
        if target_text is not None:
            target = role_position_target(target_text, interaction.guild)
            if target is None:
                message = (
                    f"Created **{role.name}**, but `{position}` is out of range - "
                    'use "1" for the bottom or "top" for the top.'
                )
                await send(interaction, success_embed("Role created", message), ephemeral=True)
                report(message)
                return
            try:
                placed_at = await place_role(interaction.guild, role, target)
            except (discord.HTTPException, ValueError):
                message = (
                    f"Created **{role.name}** but couldn't move it that high - "
                    "my top role has to sit above it."
                )
                await send(interaction, success_embed("Role created", message), ephemeral=True)
                report(message)
                return

        message = (
            f"Created {role.mention} (`{role.name}`) with {describe_permissions(flags)} permissions "
            f"at position {placed_at}."
        )
        await send(interaction, success_embed("Role created", message), ephemeral=True)
        report(message)

    @app_commands.command(name="move-role", description="Move a role up or down the role list (bot owner only)")
    @app_commands.describe(
        role="The role to move",
        position='Position in the role list: "1" is the bottom, "top" is the top',
    )
    @app_commands.default_permissions(administrator=True)
    async def move_role(
        self,
        interaction: discord.Interaction,
        role: discord.Role,
        position: str,
    ) -> None:
        allowed = await allows_owner(interaction)

        def report(message: str) -> None:
            log.info(
                "MOVE-ROLE used by %s: allowed=%s role=%s position=%s message=%s",
                interaction.user,
                allowed,
                role,
                position,
                message,
            )

        if not allowed:
            message = "🔒 This is an owner only command."
            await deny(interaction, message)
            report(message)
            return

        if interaction.guild is None:
            message = "This command only works inside a server."
            await deny(interaction, message)
            report(message)
            return

        if not bot_can_manage_roles(interaction):
            message = "I need **Administrator** or **Manage Roles** to move roles."
            await deny(interaction, message)
            report(message)
            return

        if role.is_default():
            message = "I can't move `@everyone`."
            await deny(interaction, message)
            report(message)
            return

        parsed = parse_role_position(position)
        if parsed is None:
            message = f'Unknown position `{position}` - use "1" for the bottom or "top" for the top.'
            await deny(interaction, message)
            report(message)
            return

        target = role_position_target(parsed, interaction.guild)
        if target is None:
            message = (
                f'`{position}` is out of range for me here - use "1" for the bottom '
                'or "top" for the top.'
            )
            await deny(interaction, message)
            report(message)
            return

        if role.position == target:
            message = f"**{role.name}** is already at position {target}."
            await send(interaction, success_embed("No move needed", message), ephemeral=True)
            report(message)
            return

        try:
            placed_at = await place_role(interaction.guild, role, target)
        except (discord.HTTPException, ValueError):
            message = f"Couldn't move **{role.name}** there - my top role has to sit above it."
            await deny(interaction, message)
            report(message)
            return

        message = f"Moved **{role.name}** to position {placed_at}."
        await send(interaction, success_embed("Role moved", message), ephemeral=True)
        report(message)

    @app_commands.command(name="delete-role", description="Delete a role (bot owner only)")
    @app_commands.describe(role="The role to delete")
    @app_commands.default_permissions(administrator=True)
    async def delete_role(
        self,
        interaction: discord.Interaction,
        role: discord.Role,
    ) -> None:
        allowed = await allows_owner(interaction)

        def report(message: str) -> None:
            log.info(
                "DELETE-ROLE used by %s: allowed=%s role=%s message=%s",
                interaction.user,
                allowed,
                role,
                message,
            )

        if not allowed:
            message = "🔒 This is an owner only command."
            await deny(interaction, message)
            report(message)
            return

        if interaction.guild is None:
            message = "This command only works inside a server."
            await deny(interaction, message)
            report(message)
            return

        if not bot_can_manage_roles(interaction):
            message = "I need **Administrator** or **Manage Roles** to delete roles."
            await deny(interaction, message)
            report(message)
            return

        if role.is_default():
            message = "I can't delete `@everyone`."
            await deny(interaction, message)
            report(message)
            return

        if role.managed:
            message = f"I can't delete **{role.name}** - Discord manages that role."
            await deny(interaction, message)
            report(message)
            return

        try:
            await role.delete()
        except discord.HTTPException:
            message = f"Couldn't delete **{role.name}** - my top role has to sit above it."
            await deny(interaction, message)
            report(message)
            return

        message = f"Deleted **{role.name}**."
        await send(interaction, success_embed("Role deleted", message), ephemeral=True)
        report(message)

    @app_commands.command(name="edit-role", description="Toggle a role's permissions with buttons (bot owner only)")
    @app_commands.describe(role="The role to edit")
    @app_commands.default_permissions(administrator=True)
    async def edit_role(self, interaction: discord.Interaction, role: discord.Role) -> None:
        allowed = await allows_owner(interaction)

        def report(message: str) -> None:
            log.info("EDIT-ROLE used by %s: allowed=%s role=%s message=%s", interaction.user, allowed, role, message)

        if not allowed:
            message = "🔒 This is an owner only command."
            await deny(interaction, message)
            report(message)
            return

        if interaction.guild is None:
            message = "This command only works inside a server."
            await deny(interaction, message)
            report(message)
            return

        if not bot_can_manage_roles(interaction):
            message = "I need **Administrator** or **Manage Roles** to edit role permissions."
            await deny(interaction, message)
            report(message)
            return

        if role.is_default():
            message = "I can't edit `@everyone`."
            await deny(interaction, message)
            report(message)
            return

        if role.managed:
            message = f"I can't edit **{role.name}** - Discord manages that role."
            await deny(interaction, message)
            report(message)
            return

        if not bot_outranks(interaction.guild, role):
            message = f"I can't edit **{role.name}** - my top role has to sit above it."
            await deny(interaction, message)
            report(message)
            return

        view = RolePermissionEditor(
            role=role,
            owner_id=interaction.user.id,
            grantable=bot_grantable_permissions(interaction.guild),
        )
        await send(interaction, view.build_embed(), view=view, ephemeral=True)
        view.message = await interaction.original_response()
        report(f"Opened the permission editor for **{role.name}**.")

    @app_commands.command(
        name="edit-channel",
        description="Set permission overwrites on one or more channels with buttons (bot owner only)",
    )
    @app_commands.default_permissions(administrator=True)
    async def edit_channel(self, interaction: discord.Interaction) -> None:
        allowed = await allows_owner(interaction)

        def report(message: str) -> None:
            log.info("EDIT-CHANNEL used by %s: allowed=%s message=%s", interaction.user, allowed, message)

        if not allowed:
            message = "🔒 This is an owner only command."
            await deny(interaction, message)
            report(message)
            return

        if interaction.guild is None:
            message = "This command only works inside a server."
            await deny(interaction, message)
            report(message)
            return

        if not bot_can_manage_roles(interaction):
            message = "I need **Administrator** or **Manage Roles** to edit channel permissions."
            await deny(interaction, message)
            report(message)
            return

        view = ChannelPermissionEditor(
            guild=interaction.guild,
            owner_id=interaction.user.id,
            grantable=bot_grantable_permissions(interaction.guild),
        )
        await send(interaction, view.build_embed(), view=view, ephemeral=True)
        view.message = await interaction.original_response()
        report("Opened the channel permission panel.")

    # ---------------------------------------------------------------- hijack

    @staticmethod
    def _type_schedule(text: str) -> list[float]:
        """The moment each letter lands, in seconds from the first one."""
        low, high = config.HIJACK_TYPE_DELAY
        moments: list[float] = []
        elapsed = 0.0
        for _ in text:
            elapsed += random.uniform(low, high)
            moments.append(elapsed)
        return moments

    @staticmethod
    async def _type_out(message, text: str, moments: list[float]) -> None:
        """Grow the posted message letter by letter behind the typing cursor.

        It repaints once per ``config.HIJACK_REFRESH`` second - never faster than a
        tenth of a second, so a long message can't turn into edit spam - and always
        lands on the plain text the moment the last letter is due.
        """
        started = time.monotonic()
        shown = 0
        painted = -1
        interval = max(0.1, config.HIJACK_REFRESH)
        deadline = interval
        while shown < len(text):
            target = min(deadline, moments[-1])
            await asyncio.sleep(max(target - (time.monotonic() - started), 0.0))
            elapsed = time.monotonic() - started
            while shown < len(moments) and moments[shown] <= elapsed:
                shown += 1
            if shown == len(text):
                await message.edit(content=text)
                return
            if elapsed < deadline:
                continue
            if shown != painted:
                await message.edit(content=f"{text[:shown]}{HIJACK_CURSOR}")
                painted = shown
            while deadline <= elapsed:
                deadline += interval

    async def _send_hijack(
        self,
        interaction: discord.Interaction,
        channel,
        text: str | None,
        attachment: discord.Attachment | None,
        reply_target=None,
    ) -> str | None:
        """Post the hijacked message in a channel; returns HIJACK_FAILED or None."""
        log.info(
            "OWNER %s hijacked the bot: %s",
            interaction.user,
            text or f"[attachment: {attachment.filename}]",
        )

        reference = None
        if reply_target is not None:
            if reply_target.channel.id == channel.id:
                reference = discord.MessageReference.from_message(reply_target)
            else:
                log.info(
                    "OWNER %s: reply target is in another channel, posting normally",
                    interaction.user,
                )

        try:
            file = await attachment.to_file() if attachment is not None else None
            moments = self._type_schedule(text) if text else []
            if moments and moments[-1] > 0:
                message = await channel.send(HIJACK_CURSOR, reference=reference, file=file)
                try:
                    await self._type_out(message, text, moments)
                except discord.HTTPException:
                    log.info(
                        "OWNER %s: hijack stopped typing early, the message stays as posted",
                        interaction.user,
                    )
            else:
                await channel.send(text or None, reference=reference, file=file)
        except (discord.HTTPException, OSError):
            return HIJACK_FAILED
        return None

    @app_commands.command(name="hijack", description="Make the bot post whatever you want in this channel")
    @app_commands.describe(
        text="What the bot should say (optional if you attach something)",
        attachment="An image or file to post (optional)",
        channelpicker="Pick a destination channel from a private list instead of posting here",
    )
    @app_commands.default_permissions(administrator=True)
    @owner_only()
    async def hijack(
        self,
        interaction: discord.Interaction,
        text: str | None = None,
        attachment: discord.Attachment | None = None,
        channelpicker: bool = False,
    ) -> None:
        if text is None and attachment is None:
            await send(
                interaction,
                content="❌ Give some text, an attachment, or both.",
                ephemeral=True,
            )
            return

        if (channelpicker or config.HIJACK_CHANNEL_PICKER) and interaction.guild is not None:
            channels = hijack_channels(interaction.guild)
            if channels:
                reply_target, self.reply_target = self.reply_target, None
                view = HijackChannelPicker(
                    self,
                    owner_id=interaction.user.id,
                    channels=channels,
                    text=text,
                    attachment=attachment,
                    reply_target=reply_target,
                )
                await send(interaction, view.build_embed(), view=view, ephemeral=True)
                view.message = await interaction.original_response()
                log.info("OWNER %s opened the hijack channel picker", interaction.user)
                return

        await send(interaction, content="📨 Message sent", ephemeral=True)
        channel = interaction.channel
        if channel is None:
            await interaction.edit_original_response(content=HIJACK_FAILED)
            return

        reply_target, self.reply_target = self.reply_target, None
        error = await self._send_hijack(interaction, channel, text, attachment, reply_target)
        if error is not None:
            await interaction.edit_original_response(content=error)


@app_commands.context_menu(name="Hijack Reply")
@app_commands.default_permissions(administrator=True)
@owner_only()
async def hijack_reply(interaction: discord.Interaction, message: discord.Message) -> None:
    cog: Owner | None = interaction.client.get_cog("Owner")
    if cog is None:
        await send(interaction, content=HIJACK_FAILED, ephemeral=True)
        return

    if cog.reply_target is None:
        cog.reply_target = message
        log.info("OWNER %s turned hijack reply mode ON (%s)", interaction.user, message.jump_url)
        await send(
            interaction,
            content=f"🎯 Reply mode **ON** - the next `/hijack` will reply to {message.jump_url} and then reset.",
            ephemeral=True,
        )
    else:
        cog.reply_target = None
        log.info("OWNER %s turned hijack reply mode OFF", interaction.user)
        await send(
            interaction,
            content="🎯 Reply mode **OFF** - `/hijack` posts normal messages again.",
            ephemeral=True,
        )


@app_commands.context_menu(name="Delete Message")
@app_commands.default_permissions(administrator=True)
async def delete_message(interaction: discord.Interaction, message: discord.Message) -> None:
    allowed = await allows_owner(interaction)

    def report(outcome: str) -> None:
        log.info(
            "DELETE-MESSAGE used by %s: allowed=%s message=%s",
            interaction.user,
            allowed,
            outcome,
        )

    if not allowed:
        text = "🔒 This is an owner only command."
        await deny(interaction, text)
        report(text)
        return

    if interaction.guild is not None:
        perms = interaction.app_permissions
        if not (perms.administrator or perms.manage_messages):
            text = "I need **Manage Messages** to delete that message."
            await deny(interaction, text)
            report(text)
            return

    try:
        await message.delete()
    except discord.NotFound:
        await send(interaction, content="🗑️ That message is already gone.", ephemeral=True)
        report(f"Already gone: {message.jump_url}")
    except discord.Forbidden:
        text = "❌ Discord won't let me delete that message."
        await deny(interaction, text)
        report(f"Refused by Discord: {message.jump_url}")
    except discord.HTTPException:
        text = "❌ Couldn't delete that message - try again in a moment."
        await deny(interaction, text)
        report(f"Couldn't delete: {message.jump_url}")
    else:
        await send(interaction, content="🗑️ Deleted that message.", ephemeral=True)
        report(f"Deleted {message.jump_url}")


TIMEOUT_PRESETS: tuple[tuple[str, int], ...] = (
    ("60 seconds", 60),
    ("5 minutes", 5 * 60),
    ("10 minutes", 10 * 60),
    ("1 hour", 60 * 60),
    ("1 day", 24 * 60 * 60),
    ("1 week", 7 * 24 * 60 * 60),
)
PANEL_TIMEOUT = 120.0


class TimeoutButton(discord.ui.Button):
    """One of Discord's own preset durations."""

    def __init__(self, *, label: str, seconds: int, row: int) -> None:
        super().__init__(label=label, style=discord.ButtonStyle.danger, row=row)
        self.seconds = seconds

    async def callback(self, interaction: discord.Interaction) -> None:
        panel: TimeoutPanel = self.view
        await panel.apply(interaction, self.seconds, self.label)


class LiftTimeoutButton(discord.ui.Button):
    """Takes back whatever the presets did."""

    def __init__(self) -> None:
        super().__init__(label="Lift the timeout", style=discord.ButtonStyle.success, row=2)

    async def callback(self, interaction: discord.Interaction) -> None:
        panel: TimeoutPanel = self.view
        await panel.apply(interaction, None, self.label)


class TimeoutPanel(discord.ui.View):
    """Ephemeral button panel that mutes a member for one of Discord's preset lengths."""

    def __init__(self, *, member: discord.Member, opener_id: int) -> None:
        super().__init__(timeout=PANEL_TIMEOUT)
        self.member = member
        self.opener_id = opener_id
        self.message: discord.Message | None = None
        for index, (label, seconds) in enumerate(TIMEOUT_PRESETS):
            self.add_item(TimeoutButton(label=label, seconds=seconds, row=index // 5))
        self.add_item(LiftTimeoutButton())

    async def apply(self, interaction: discord.Interaction, seconds: int | None, label: str) -> None:
        member = self.member
        until = None if seconds is None else discord.utils.utcnow() + timedelta(seconds=seconds)
        applied = True
        try:
            await member.timeout(until)
        except discord.Forbidden:
            applied = False
            embed = error_embed(f"I can't touch {member.mention} - my role sits too low in this server.")
            outcome = "refused - my role sits too low"
        except discord.HTTPException:
            applied = False
            embed = error_embed("Discord refused that timeout - give it another go in a moment.")
            outcome = "refused by Discord"
        else:
            if until is None:
                embed = success_embed("Timeout lifted", f"{member.mention} can talk again.")
                outcome = f"Lifted the timeout from {member.mention}"
            else:
                stamp = int(until.timestamp())
                embed = success_embed(
                    "Member timed out",
                    f"{member.mention} stays muted for **{label}** - until <t:{stamp}:f>.",
                )
                outcome = f"Timed out {member.mention} for {label} (until <t:{stamp}:f>)"
        log.info(
            "OWNER %s timeout panel: target=%s preset=%s message=%s",
            interaction.user,
            member,
            label,
            outcome,
        )
        if applied:
            for item in self.children:
                item.disabled = True
            self.stop()
        await interaction.response.edit_message(embed=embed, view=self)

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        if interaction.user.id == self.opener_id:
            return True
        await interaction.response.send_message(
            "Only the person who opened this panel can use these buttons.", ephemeral=True
        )
        return False

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True
        if self.message is None:
            return
        try:
            await self.message.edit(view=self)
        except discord.HTTPException:
            pass


@app_commands.context_menu(name="Timeout")
@app_commands.default_permissions(administrator=True)
@owner_only()
async def timeout_member(interaction: discord.Interaction, target: discord.Member) -> None:
    guild = interaction.guild
    if guild is None:
        await deny(interaction, "Timeouts only exist in a server - run this from one.")
        return

    perms = interaction.app_permissions
    if not (perms.administrator or perms.moderate_members):
        await deny(interaction, "I need **Moderate Members** to time people out.")
        return

    member = guild.get_member(target.id)
    if member is None:
        try:
            member = await guild.fetch_member(target.id)
        except discord.HTTPException:
            member = None
    if member is None:
        await deny(interaction, f"{target.mention} isn't in this server.")
        return

    panel = TimeoutPanel(member=member, opener_id=interaction.user.id)
    embed = base_embed(
        "⌛ Time out a member",
        f"Pick how long **{member.mention}** stays muted, or lift a timeout that's already on.\n"
        f"Only {interaction.user.mention} can press these.",
    )
    log.info("OWNER %s opened the timeout panel for %s", interaction.user, member)
    try:
        panel.message = await interaction.user.send(embed=embed, view=panel)
    except discord.HTTPException:
        await send(interaction, embed, view=panel, ephemeral=True)
        panel.message = await interaction.original_response()
    else:
        await send(
            interaction,
            base_embed(
                "⌛ Time out a member",
                f"The panel for **{member.mention}** is in your DMs - a timeout there can't stop "
                "you pressing the buttons.",
            ),
            ephemeral=True,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Owner(bot))
    bot.tree.add_command(hijack_reply)
    bot.tree.add_command(delete_message)
    bot.tree.add_command(timeout_member)
