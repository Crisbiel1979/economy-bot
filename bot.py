"""Entry point: loads the cogs, syncs slash commands, wires up error handling."""

import asyncio
import json
import logging
import sys
import time

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

import config
from backups import BackupRepo
from database import Database
from utils import send, watch_interaction

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("economy")

COGS = ("cogs.economy", "cogs.gambling", "cogs.crime", "cogs.auction", "cogs.giveaway", "cogs.owner")

PERMISSION_TYPE_ROLE = 1
PERMISSION_TYPE_USER = 2

API_BASE = "https://discord.com/api/v10"
TOKEN_URL = f"{API_BASE}/oauth2/token"
PERMISSIONS_SCOPE = "applications.commands.permissions.update"


class OwnerLockError(Exception):
    """A problem that would repeat in every guild, so the whole lock pass stops."""

    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


def _permission_key(entry: dict) -> tuple[int, str]:
    """Ordering for overwrite entries so the same set always compares equal."""
    return int(entry.get("type", 0)), str(entry.get("id"))

HELP_SECTIONS = (
    ("💼 Economy", "/balance, /deposit, /withdraw, /pay, /daily, /work, /fish, /leaderboard"),
    ("🛒 Shop", "/shop, /buy, /sell, /inventory, /use, /iteminfo"),
    ("🎲 Risk it", "/gamble, /crime, /heist, /rob"),
    ("🔨 Auction", "/auction create, /auction list, /auction bid, /auction cancel"),
    ("🎉 Giveaway", "/giveaway buebs, /giveaway item, /giveaway custom, /giveaway list, /giveaway cancel"),
    ("⛓️ Jail", "/jail, /bustout, /bail"),
    (
        "🛠️ Bot owner",
        "/owner give-money, /owner take-money, /owner set, /owner give-item, /owner take-item, "
        + "/owner free, /owner reset, /owner reset-cooldowns",
    ),
)


@app_commands.command(name="help", description="List every command in the bot")
async def help_command(interaction: discord.Interaction) -> None:
    embed = discord.Embed(
        title="📖 Economy bot commands",
        description="Earn buebs, gamble them away, rob your friends - try not to get caught.",
        color=0x3498DB,
    )
    for title, body in HELP_SECTIONS:
        embed.add_field(name=title, value=body, inline=False)
    embed.set_footer(text="One wallet everywhere: your buebs follow you across servers and DMs")
    await send(interaction, embed)


class EconomyBot(commands.Bot):
    def __init__(self) -> None:
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=discord.Intents.default(),
            help_command=None,
            allowed_contexts=app_commands.AppCommandContext(
                guild=True,
                dm_channel=True,
                private_channel=True,
            ),
            allowed_installs=app_commands.AppInstallationType(guild=True, user=True),
        )
        self.db = Database(config.DB_PATH)
        self.backups = BackupRepo(
            config.DB_PATH,
            config.BACKUP_DIR,
            remote=config.BACKUP_GIT_REMOTE,
            shared=config.BACKUP_SHARED_BRANCH,
        )
        self.owner_lock_done = False
        self._lock_owner_ids: set[str] | None = None
        self._lock_command_ids: dict[str, str] | None = None
        self._bearer_http: aiohttp.ClientSession | None = None
        self._bearer: tuple[str, float] | None = None
        self._backup_done = False
        self._autosave_task: asyncio.Task | None = None
        self._autosave_stop = asyncio.Event()

    def bearer_session(self) -> aiohttp.ClientSession:
        """The session used for Bearer-token calls (Discord rejects bot tokens there)."""
        if self._bearer_http is None or self._bearer_http.closed:
            self._bearer_http = aiohttp.ClientSession()
        return self._bearer_http

    async def bearer_token(self) -> str:
        """A client-credentials token carrying the command-permissions scope."""
        now = time.monotonic()
        if self._bearer is not None and now < self._bearer[1]:
            return self._bearer[0]
        if not config.DISCORD_CLIENT_SECRET:
            raise OwnerLockError(
                "DISCORD_CLIENT_SECRET is missing - copy it from the Developer Portal's "
                "OAuth2 page into .env"
            )

        auth = aiohttp.BasicAuth(str(self.application_id), config.DISCORD_CLIENT_SECRET)
        data = {"grant_type": "client_credentials", "scope": PERMISSIONS_SCOPE}
        async with self.bearer_session().post(TOKEN_URL, data=data, auth=auth) as response:
            payload = await response.json()
            if response.status != 200:
                raise OwnerLockError(f"token request failed: {response.status} {payload}", response.status)
        scope = set(str(payload.get("scope", "")).split())
        if PERMISSIONS_SCOPE not in scope:
            raise OwnerLockError(f"token came back without the {PERMISSIONS_SCOPE} scope: {sorted(scope)}")
        token = payload["access_token"]
        self._bearer = (token, now + int(payload.get("expires_in", 604800)) - 60)
        return token

    async def edit_command_permissions(self, guild_id: int, command_id: str, payload: dict) -> None:
        """Write one command's per-guild overwrites using the Bearer token."""
        token = await self.bearer_token()
        url = (
            f"{API_BASE}/applications/{self.application_id}/guilds/{guild_id}"
            f"/commands/{command_id}/permissions"
        )
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        for _ in range(5):
            async with self.bearer_session().put(url, json=payload, headers=headers) as response:
                if response.status < 400:
                    return
                body = await response.text()
                if response.status == 429:
                    await asyncio.sleep(self._retry_after(body))
                    continue
                raise OwnerLockError(
                    f"permissions write refused: {response.status} {body}",
                    response.status,
                )
        raise OwnerLockError("permissions write kept hitting Discord's rate limit", 429)

    @staticmethod
    def _retry_after(body: str) -> float:
        """How long to wait after a 429 - Discord's retry_after, with a floor and a cap."""
        try:
            wait = float(json.loads(body).get("retry_after", 1.0))
        except (ValueError, TypeError, AttributeError):
            wait = 1.0
        return min(max(wait, 0.5) + 0.5, 30.0)

    async def owner_user_ids(self) -> set[str]:
        """Every user the owner gate lets through, as Discord permission ids."""
        ids = {str(owner_id) for owner_id in config.OWNER_IDS}
        info = await self.application_info()
        if info.team:
            ids.update(
                str(member.id)
                for member in info.team.members
                if member.role in (discord.TeamMemberRole.admin, discord.TeamMemberRole.developer)
            )
        else:
            ids.add(str(info.owner.id))
        return ids

    async def owner_command_ids(self) -> dict[str, str]:
        """Name -> id for each owner-only command Discord already knows about."""
        commands = await self.http.get_global_commands(self.application_id)
        return {c["name"]: str(c["id"]) for c in commands if c["name"] in config.OWNER_COMMANDS}

    async def current_permissions(self, guild_id: int, command_id: str) -> list:
        """What Discord has stored for that command's overwrites, sorted for comparison.

        Falls back to an empty list when it can't be read, so the caller rewrites.
        """
        try:
            data = await self.http.get_application_command_permissions(
                self.application_id, guild_id, command_id
            )
        except discord.HTTPException:
            return []
        return sorted(data.get("permissions", []), key=_permission_key)

    async def lock_owner_commands(self, guild: discord.Guild) -> int:
        """Make the owner-only commands visible to nobody but the owners in one guild.

        Discord has no per-user hiding for slash commands, so this writes the
        per-guild permission overwrites: deny @everyone, allow the owner(s).
        The write needs a Bearer token - Discord rejects bot tokens there.
        Commands already holding the right overwrites are left alone.
        Returns how many commands were locked.
        """
        if self._lock_owner_ids is None:
            self._lock_owner_ids = await self.owner_user_ids()
        if self._lock_command_ids is None:
            self._lock_command_ids = await self.owner_command_ids()

        guild_commands = await self.http.get_guild_commands(self.application_id, guild.id)
        wanted = sorted(
            [
                {"id": str(guild.id), "type": PERMISSION_TYPE_ROLE, "permission": False},
                *(
                    {"id": owner_id, "type": PERMISSION_TYPE_USER, "permission": True}
                    for owner_id in sorted(self._lock_owner_ids)
                ),
            ],
            key=_permission_key,
        )
        payload = {"permissions": wanted}

        locked = 0
        for name, command_id in self._lock_command_ids.items():
            targets = {command_id}
            targets.update(str(c["id"]) for c in guild_commands if c["name"] == name)
            for target in sorted(targets):
                if await self.current_permissions(guild.id, target) == wanted:
                    continue
                await self.edit_command_permissions(guild.id, target, payload)
                locked += 1
        return locked

    async def lock_owner_commands_everywhere(self, guilds: list | None = None) -> None:
        """Apply the lock across the bot's guilds; failures are logged, never raised."""
        for guild in self.guilds if guilds is None else guilds:
            try:
                locked = await self.lock_owner_commands(guild)
            except OwnerLockError as exc:
                if exc.status in (0, 401):
                    log.warning(
                        "Owner-command lock stopped: %s - the owner commands stay admin-only",
                        exc,
                    )
                    return
                if exc.status == 403:
                    log.warning(
                        "Couldn't hide owner commands in %s: %s - it stays admin-only there",
                        guild.name,
                        exc,
                    )
                    continue
                log.warning("Couldn't hide owner commands in %s: %s", guild.name, exc)
            except discord.HTTPException as exc:
                log.warning("Couldn't hide owner commands in %s: %s", guild.name, exc)
            else:
                log.info(
                    "Hid %d owner command(s) from everyone but %d owner(s) in %s",
                    locked,
                    len(self._lock_owner_ids or ()),
                    guild.name,
                )

    async def setup_hook(self) -> None:
        await self.backups.startup()
        await self.db.connect()
        if config.AUTOSAVE_SECONDS > 0:
            self._autosave_task = asyncio.create_task(self._autosave_loop())
        for cog in COGS:
            await self.load_extension(cog)
            log.info("Loaded %s", cog)

        self.tree.add_command(help_command)
        self.tree.on_error = self.on_app_command_error

        if config.TEST_GUILD_ID:
            guild = discord.Object(id=config.TEST_GUILD_ID)
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            log.info("Synced %d commands to test guild %s", len(synced), config.TEST_GUILD_ID)

        synced = await self.tree.sync()
        log.info("Synced %d commands globally", len(synced))

    async def on_ready(self) -> None:
        log.info("Logged in as %s (%s)", self.user, self.user and self.user.id)
        await self.change_presence(activity=discord.Game(name="/gamble | /crime | /heist"))
        if not self.owner_lock_done:
            self.owner_lock_done = True
            await self.lock_owner_commands_everywhere()
        await self.report_recovered_backup()

    async def report_recovered_backup(self) -> None:
        """Tell the owners that the last run ended without publishing its economy."""
        saved = self.backups.recovered_at
        if saved is None:
            return
        self.backups.recovered_at = None
        note = (
            f"The last run didn't shut down cleanly. I restored the economy saved {saved}."
        )
        try:
            owners = await self.owner_user_ids()
        except discord.HTTPException:
            log.warning("Could not reach Discord to report the recovered backup")
            return
        for owner_id in sorted(owners):
            try:
                user = self.get_user(int(owner_id)) or await self.fetch_user(int(owner_id))
                await user.send(note)
            except (discord.HTTPException, ValueError):
                log.warning("Could not tell owner %s about the recovered backup", owner_id)

    async def on_guild_join(self, guild: discord.Guild) -> None:
        if self.owner_lock_done:
            await self.lock_owner_commands_everywhere([guild])

    async def on_interaction(self, interaction: discord.Interaction) -> None:
        if interaction.type is discord.InteractionType.application_command:
            watch_interaction(interaction)

    async def close(self) -> None:
        if self._autosave_task is not None:
            self._autosave_stop.set()
            await self._autosave_task
            self._autosave_task = None
        await self.db.close()
        if not self._backup_done:
            self._backup_done = True
            await self.backups.shutdown()
        if self._bearer_http is not None:
            await self._bearer_http.close()
        await super().close()

    async def _autosave_loop(self) -> None:
        """Push mid-run progress so a crash costs minutes instead of a session."""
        while not self._autosave_stop.is_set():
            try:
                await asyncio.wait_for(
                    self._autosave_stop.wait(), timeout=config.AUTOSAVE_SECONDS
                )
            except TimeoutError:
                await self.backups.autosave()

    async def member_ids(self, guild_id: int) -> list[int]:
        """Every non-bot member of a guild, pulled over REST (no members intent needed)."""
        ids: list[int] = []
        after = None
        for _ in range(20):
            batch = await self.http.get_members(guild_id, 1000, after)
            if not batch:
                break
            ids.extend(int(payload["user"]["id"]) for payload in batch if not payload["user"].get("bot"))
            after = int(batch[-1]["user"]["id"])
            if len(batch) < 1000:
                break
        return ids

    async def on_app_command_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        original = getattr(error, "original", error)
        if isinstance(error, app_commands.MissingPermissions):
            message = "You don't have permission to do that."
        elif isinstance(error, app_commands.BotMissingPermissions):
            message = "I'm missing permissions for that command."
        elif isinstance(error, app_commands.CheckFailure):
            message = str(error).strip() or "You can't run that command."
        else:
            log.exception("Command %s failed", interaction.command and interaction.command.name, exc_info=original)
            message = "Something went wrong running that command. Try again in a moment."

        try:
            await send(interaction, content=message, ephemeral=True)
        except discord.HTTPException:
            pass


async def main() -> None:
    if not config.DISCORD_TOKEN or config.DISCORD_TOKEN.startswith("your-bot"):
        log.error("DISCORD_TOKEN is missing. Copy .env.example to .env and fill it in.")
        sys.exit(1)

    bot = EconomyBot()
    async with bot:
        await bot.start(config.DISCORD_TOKEN)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Shutting down")
