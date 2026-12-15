"""Tunable settings and static game data for the economy bot."""

import os

from dotenv import load_dotenv

load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "")
DISCORD_CLIENT_SECRET = os.getenv("DISCORD_CLIENT_SECRET", "")
TEST_GUILD_ID = int(os.getenv("DISCORD_TEST_GUILD_ID", "0") or 0) or None
DB_PATH = os.getenv("DB_PATH", "economy.db")
BACKUP_DIR = os.getenv("BACKUP_DIR", "backups/data")
BACKUP_GIT_REMOTE = os.getenv("BACKUP_GIT_REMOTE", "")
BACKUP_SHARED_BRANCH = os.getenv("BACKUP_SHARED_BRANCH", "economy")
AUTOSAVE_SECONDS = max(0, int(os.getenv("AUTOSAVE_SECONDS", "300") or 0))

OWNER_IDS: set[int] = {
    int(part.strip())
    for part in os.getenv("OWNER_IDS", "").replace(";", ",").split(",")
    if part.strip().isdigit()
}

OWNER_COMMANDS: tuple[str, ...] = (
    "register",
    "database",
    "edit-role",
    "edit-channel",
    "make-role",
    "move-role",
    "delete-role",
    "give-role",
    "owner",
    "Hijack Reply",
    "Delete Message",
    "Timeout",
)

CURRENCY = "buebs"
COIN = "🪙"

STARTING_CASH = 500

DAILY_COOLDOWN = 20 * 60 * 60
DAILY_STREAK_WINDOW = 44 * 60 * 60
DAILY_STREAK_BONUS = 50
DAILY_STREAK_CAP = 7
WORK_COOLDOWN = 5 * 60
CRIME_COOLDOWN = 3 * 60
ROB_COOLDOWN = 10 * 60
HEIST_COOLDOWN = 15 * 60

HIJACK_TYPE_DELAY = (0.05, 0.05)
HIJACK_REFRESH = 1.0

SLOW_REPLY_AFTER = 1.0
SLOW_REPLY_TTL = 600.0

LEADERBOARD_SIZE = 10

ITEMS = {
    "lockpick": {
        "name": "Lockpick",
        "emoji": "🗝️",
        "price": 500,
        "usable": True,
        "mythical": False,
        "secret": False,
        "description": "Slip out of jail instantly and shave one strike off your record. `/use lockpick`",
    },
    "lucky_charm": {
        "name": "Lucky Charm",
        "emoji": "🍀",
        "price": 750,
        "usable": True,
        "mythical": False,
        "secret": False,
        "description": "+10% win chance on your next 3 gambles. `/use lucky_charm`",
    },
    "energy_drink": {
        "name": "Energy Drink",
        "emoji": "🥤",
        "price": 300,
        "usable": True,
        "mythical": False,
        "secret": False,
        "description": "Cuts whatever is left of your `/work` cooldown in half. `/use energy_drink`",
    },
    "body_armor": {
        "name": "Body Armor",
        "emoji": "🦺",
        "price": 1200,
        "usable": False,
        "mythical": False,
        "secret": False,
        "description": "Auto-equips: blocks the next robbery attempt against you, then breaks.",
    },
    "vault": {
        "name": "Home Vault",
        "emoji": "🔐",
        "price": 2000,
        "usable": False,
        "mythical": False,
        "secret": False,
        "description": "Auto-equips: halves the cash you lose if someone robs you (protects once).",
    },
    "glock_18": {
        "name": "Glock 18",
        "emoji": "🔫",
        "price": 2500,
        "usable": False,
        "mythical": False,
        "secret": False,
        "description": "Auto-equips: +10% on every /crime, /rob and /heist. Wears out fast - see /iteminfo for when it blows.",
    },
    "phoenix_feather": {
        "name": "Phoenix Feather",
        "emoji": "🪶",
        "price": 30000,
        "usable": True,
        "mythical": True,
        "secret": False,
        "description": "Mythical. Burns your sentence away: frees you from jail and wipes every strike.",
    },
    "star_shard": {
        "name": "Star Shard",
        "emoji": "✨",
        "price": 25000,
        "usable": True,
        "mythical": True,
        "secret": False,
        "description": "Mythical. Adds 3x the Lucky Charm charges to your gambles.",
    },
    "time_turner": {
        "name": "Time Turner",
        "emoji": "⏳",
        "price": 40000,
        "usable": True,
        "mythical": True,
        "secret": False,
        "description": "Mythical. Clears every cooldown at once: /daily, /work, /crime, /rob and /heist.",
    },
    "loaded_dice": {
        "name": "Loaded Dice",
        "emoji": "🎲",
        "price": 75000,
        "usable": True,
        "mythical": True,
        "secret": True,
        "description": "Secret. Weights a single roll: your next /gamble wins every time.",
    },
    "ak47": {
        "name": "AK-47",
        "emoji": "🔥",
        "price": 50000,
        "usable": False,
        "mythical": True,
        "secret": False,
        "description": (
            "Mythical rifle, auto-equips: +20% on every /crime, /rob and /heist and it never breaks. "
            "Ten rounds in the magazine, then a one minute reload - see /iteminfo."
        ),
    },
}


def rarity(meta: dict) -> str | None:
    """The tier the shop refuses to sell - Secret outranks Mythical."""
    if meta["secret"]:
        return "Secret"
    if meta["mythical"]:
        return "Mythical"
    return None
