"""Pure game math. No I/O, no Discord - everything here is unit testable.

Every function takes an optional ``rng`` so tests can inject ``random.Random(seed)``.
"""

import random
import time

from config import DAILY_STREAK_BONUS, DAILY_STREAK_CAP, ITEMS, rarity

DEFAULT_RNG = random


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


# --------------------------------------------------------------------------- daily

DAILY_BASE = (200, 400)


def daily_payout(streak: int, rng=DEFAULT_RNG) -> int:
    """Streak counts the days already claimed before today."""
    bonus = min(max(streak, 0), DAILY_STREAK_CAP) * DAILY_STREAK_BONUS
    return rng.randint(*DAILY_BASE) + bonus


# --------------------------------------------------------------------------- work

WORK_JOBS = [
    ("delivery rider", 60, 160, 0.06),
    ("barista", 50, 140, 0.05),
    ("tutor", 80, 190, 0.04),
    ("freelance dev", 110, 260, 0.10),
    ("bouncer", 90, 220, 0.07),
    ("street magician", 40, 300, 0.12),
]


def work_payout(rng=DEFAULT_RNG) -> tuple[str, int, bool]:
    """Return (job title, coins, got_paid). ``got_paid`` False means you were sent home."""
    title, low, high, fail_chance = rng.choice(WORK_JOBS)
    if rng.random() < fail_chance:
        return title, 0, False
    return title, rng.randint(low, high), True


# --------------------------------------------------------------------------- gamble

GAMBLE_WIN_THRESHOLD = 45
GAMBLE_JACKPOT_THRESHOLD = 3
GAMBLE_LUCK_BONUS = 10
GAMBLE_JACKPOT_LUCK_BONUS = 2
GAMBLE_JACKPOT_MULTIPLIER = 5
GAMBLE_WIN_MULTIPLIER = 2
GAMBLE_MIN = 10
GAMBLE_MAX = 250_000
GAMBLE_LUCK_CHARGES = 3


def gamble_roll(rng=DEFAULT_RNG) -> int:
    return rng.randint(1, 100)


def rigged_roll(rng=DEFAULT_RNG) -> int:
    """A roll parked inside the winning band - loaded dice can't lose."""
    return rng.randint(GAMBLE_JACKPOT_THRESHOLD + 1, GAMBLE_WIN_THRESHOLD)


def gamble_payout(amount: int, roll: int, luck: bool = False) -> tuple[int, str]:
    """Return (coins returned to the wallet, result key).

    The returned amount includes the stake: a win doubles the bet, a jackpot
    pays 5x, a loss pays nothing.
    """
    win_at = GAMBLE_WIN_THRESHOLD + (GAMBLE_LUCK_BONUS if luck else 0)
    jackpot_at = GAMBLE_JACKPOT_THRESHOLD + (GAMBLE_JACKPOT_LUCK_BONUS if luck else 0)
    if roll <= jackpot_at:
        return amount * GAMBLE_JACKPOT_MULTIPLIER, "jackpot"
    if roll <= win_at:
        return amount * GAMBLE_WIN_MULTIPLIER, "win"
    return 0, "lose"


# --------------------------------------------------------------------------- crime

CRIMES = {
    "pickpocket": {
        "name": "Pickpocket a tourist",
        "emoji": "👛",
        "chance": 0.70,
        "low": 30,
        "high": 120,
        "fine": 60,
        "jail": 90,
    },
    "shoplift": {
        "name": "Shoplift from a store",
        "emoji": "🛍️",
        "chance": 0.60,
        "low": 80,
        "high": 300,
        "fine": 200,
        "jail": 180,
    },
    "atm": {
        "name": "Hack an ATM",
        "emoji": "🏧",
        "chance": 0.50,
        "low": 150,
        "high": 700,
        "fine": 350,
        "jail": 300,
    },
    "smuggle": {
        "name": "Smuggle contraband",
        "emoji": "📦",
        "chance": 0.45,
        "low": 300,
        "high": 1100,
        "fine": 600,
        "jail": 480,
    },
    "painting": {
        "name": "Steal a museum painting",
        "emoji": "🖼️",
        "chance": 0.32,
        "low": 800,
        "high": 2600,
        "fine": 1400,
        "jail": 900,
    },
}


def crime_outcome(key: str, rng=DEFAULT_RNG, *, bonus: float = 0.0) -> dict:
    """Return the whole result: success, payout, fine and jail seconds."""
    crime = CRIMES[key]
    if rng.random() < crime["chance"] + bonus:
        return {"success": True, "payout": rng.randint(crime["low"], crime["high"]), "fine": 0, "jail": 0}
    return {"success": False, "payout": 0, "fine": crime["fine"], "jail": crime["jail"]}


# --------------------------------------------------------------------------- heist

HEISTS = {
    "store": {
        "name": "Corner Store",
        "emoji": "🏪",
        "chance": 0.75,
        "low": 100,
        "high": 450,
        "fine": 100,
        "jail": 180,
        "delay": 5,
    },
    "jewelry": {
        "name": "Jewelry Store",
        "emoji": "💎",
        "chance": 0.58,
        "low": 400,
        "high": 1400,
        "fine": 500,
        "jail": 420,
        "delay": 6,
    },
    "bank": {
        "name": "National Bank",
        "emoji": "🏦",
        "chance": 0.40,
        "low": 1200,
        "high": 4200,
        "fine": 1500,
        "jail": 900,
        "delay": 8,
    },
    "casino": {
        "name": "The Golden Casino",
        "emoji": "🎰",
        "chance": 0.28,
        "low": 2500,
        "high": 9000,
        "fine": 3000,
        "jail": 1200,
        "delay": 10,
    },
}


def heist_outcome(key: str, rng=DEFAULT_RNG, *, bonus: float = 0.0) -> dict:
    target = HEISTS[key]
    if rng.random() < target["chance"] + bonus:
        return {"success": True, "payout": rng.randint(target["low"], target["high"]), "fine": 0, "jail": 0}
    return {"success": False, "payout": 0, "fine": target["fine"], "jail": target["jail"]}


# --------------------------------------------------------------------------- robbery

ROB_MIN_VICTIM_CASH = 50
ROB_BASE_CHANCE = 0.50
ROB_JAILED_BONUS = 0.25
ROB_RICH_TARGET_PENALTY = 0.10
ROB_CHANCE_FLOOR = 0.15
ROB_CHANCE_CEILING = 0.90
ROB_TAKE_MIN = 0.20
ROB_TAKE_MAX = 0.45
ROB_FAIL_FINE_MIN = 0.10
ROB_FAIL_FINE_MAX = 0.20
ROB_FAIL_JAIL = (180, 420)


def rob_chance(
    attacker_cash: int,
    attacker_bank: int,
    victim_cash: int,
    victim_bank: int,
    victim_jailed: bool,
    *,
    bonus: float = 0.0,
) -> float:
    chance = ROB_BASE_CHANCE + bonus
    if victim_jailed:
        chance += ROB_JAILED_BONUS
    victim_net = victim_cash + victim_bank
    attacker_net = attacker_cash + attacker_bank
    if victim_net >= attacker_net * 5:
        chance -= ROB_RICH_TARGET_PENALTY
    return clamp(chance, ROB_CHANCE_FLOOR, ROB_CHANCE_CEILING)


def rob_take(victim_cash: int, rng=DEFAULT_RNG) -> int:
    """How many coins leave the victim's wallet (before vault/protection)."""
    if victim_cash <= 0:
        return 0
    return max(1, int(victim_cash * rng.uniform(ROB_TAKE_MIN, ROB_TAKE_MAX)))


def rob_fail_fine(cash: int, rng=DEFAULT_RNG) -> int:
    return int(cash * rng.uniform(ROB_FAIL_FINE_MIN, ROB_FAIL_FINE_MAX))


def rob_fail_jail(rng=DEFAULT_RNG) -> int:
    return rng.randint(*ROB_FAIL_JAIL)


# --------------------------------------------------------------------------- weapons

GLOCK_18_ID = "glock_18"
AK47_ID = "ak47"

GLOCK_18_BONUS = 0.10
GLOCK_18_BREAK_RAMP = {3: 0.25, 4: 0.50, 5: 0.75, 6: 1.0}
AK47_BONUS = 0.20
AK47_AMMO = 10
AK47_RELOAD = 60


def glock_break_chance(shot_number: int) -> float:
    """Chance the pistol blows up on its ``shot_number``th shot."""
    if shot_number <= 2:
        return 0.0
    return GLOCK_18_BREAK_RAMP.get(shot_number, 1.0)


def ordinal(number: int) -> str:
    if 10 <= number % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    return f"{number}{suffix}"


def break_ramp_text() -> str:
    """The whole wear-and-tear table, for /iteminfo."""
    return " - ".join(
        f"{ordinal(shot)} shot {int(glock_break_chance(shot) * 100)}%"
        for shot in sorted(GLOCK_18_BREAK_RAMP)
    )


# --------------------------------------------------------------------------- fish

FISH_MISS = {
    "key": "boot",
    "name": "Old Boot",
    "emoji": "🥾",
    "chance": 0.14,
    "low": 0,
    "high": 0,
    "tier": "Miss",
}

FISH_CATCHES = (
    {"key": "minnow", "name": "Minnow", "emoji": "🐟", "chance": 0.36, "low": 40, "high": 90, "tier": "Common"},
    {"key": "salmon", "name": "Salmon", "emoji": "🐠", "chance": 0.24, "low": 90, "high": 180, "tier": "Uncommon"},
    {"key": "tuna", "name": "Tuna", "emoji": "🍣", "chance": 0.15, "low": 180, "high": 360, "tier": "Rare"},
    {"key": "swordfish", "name": "Swordfish", "emoji": "🗡️", "chance": 0.08, "low": 360, "high": 720, "tier": "Epic"},
    {"key": "golden_koi", "name": "Golden Koi", "emoji": "🌟", "chance": 0.024, "low": 900, "high": 1800, "tier": "Legendary"},
    {"key": "baby_kraken", "name": "Baby Kraken", "emoji": "🐙", "chance": 0.005, "low": 2500, "high": 5000, "tier": "Mythical"},
    {"key": "moonfish", "name": "Moonfish", "emoji": "🌙", "chance": 0.001, "low": 8000, "high": 15000, "tier": "Secret"},
)

FISH_TRIDENT_BOOST = {
    "Common": 0.5,
    "Uncommon": 1.0,
    "Rare": 1.5,
    "Epic": 2.0,
    "Legendary": 3.0,
    "Mythical": 3.0,
    "Secret": 3.0,
}
FISH_NET_BONUS = 0.25
FISH_TRIDENT_BONUS = 1.0
FISH_BAIT_CHARGES = 3
FISH_MOONWATER_CHARGES = 4
FISH_KRAKEN_JACKPOT = 50_000

FISH_ITEM_DROPS = (
    ("worm_bait", 0.08),
    ("coffee", 0.06),
    ("fishing_net", 0.025),
    ("moonwater_vial", 0.004),
    ("poseidon_trident", 0.003),
    ("kraken_scale", 0.001),
    ("vip_card", 0.001),
)


def _weighted_fish(entries: list[dict], rng=DEFAULT_RNG) -> dict:
    total = sum(entry["chance"] for entry in entries)
    roll = rng.random() * total
    upto = 0.0
    for entry in entries:
        upto += entry["chance"]
        if roll < upto:
            return entry
    return entries[-1]


def fish_catch(
    rng=DEFAULT_RNG,
    *,
    bait: bool = False,
    trident: bool = False,
    jackpot: bool = False,
) -> dict:
    """Pick what comes out of the water on one `/fish` cast."""
    if jackpot:
        return {
            "key": "kraken",
            "name": "Kraken",
            "emoji": "🐙",
            "tier": "Secret",
            "coins": FISH_KRAKEN_JACKPOT,
            "caught": True,
        }
    entries: list[dict] = []
    if not bait:
        miss = dict(FISH_MISS)
        if trident:
            miss["chance"] *= 0.5
        entries.append(miss)
    for catch in FISH_CATCHES:
        entry = dict(catch)
        if trident:
            entry["chance"] *= FISH_TRIDENT_BOOST[entry["tier"]]
        entries.append(entry)
    entry = _weighted_fish(entries, rng)
    caught = entry["key"] != FISH_MISS["key"]
    return {
        "key": entry["key"],
        "name": entry["name"],
        "emoji": entry["emoji"],
        "tier": entry["tier"],
        "coins": rng.randint(entry["low"], entry["high"]) if caught else 0,
        "caught": caught,
    }


def fish_payout(coins: int, *, net: bool = False, trident: bool = False) -> int:
    """What the dock pays after your fishing gear adds its cut."""
    bonus = (FISH_NET_BONUS if net else 0.0) + (FISH_TRIDENT_BONUS if trident else 0.0)
    return round(coins * (1.0 + bonus))


def fish_item_drop(rng=DEFAULT_RNG, *, trident: bool = False) -> str | None:
    """A piece of gear snagged alongside the catch, if any."""
    scale = 2.0 if trident else 1.0
    roll = rng.random()
    upto = 0.0
    for item_id, chance in FISH_ITEM_DROPS:
        upto += chance * scale
        if roll < upto:
            return item_id
    return None


# --------------------------------------------------------------------------- shop

SELL_RATE = 0.50


def sell_price(item_id: str) -> int:
    """What a fence pays: shop price for the tiers that can't be bought, a cut for the rest."""
    meta = ITEMS[item_id]
    if rarity(meta):
        return meta["price"]
    return int(meta["price"] * SELL_RATE)


# --------------------------------------------------------------------------- bank

BANK_TAX_RATE = 0.01


def bank_tax(amount: int) -> int:
    """What the bank skims off the top of every deposit."""
    return int(amount * BANK_TAX_RATE)


def deposit_tax(bank_before: int, amount: int) -> int:
    """Tax owed for a deposit: the 1% of the new balance minus the 1% already covered.

    Splitting one deposit into smaller ones therefore costs exactly the same as
    depositing it in one go.
    """
    return bank_tax(bank_before + amount) - bank_tax(bank_before)


# --------------------------------------------------------------------------- jail

BUSTOUT_FAIL_EXTRA = 45
BAIL_BASE = 250
BAIL_PER_STRIKE = 250
BAIL_MAX = 1500
MAX_STRIKES = 5


def bail_cost(strikes: int) -> int:
    return min(BAIL_BASE + max(strikes - 1, 0) * BAIL_PER_STRIKE, BAIL_MAX)


def unpaid_fine_jail(unpaid: int) -> int:
    """Extra seconds of jail for every fine coin you could not pay."""
    return unpaid // 5


def next_jail_time(current_until: int, seconds: int, ts: int | None = None) -> int:
    """Stack new jail time onto an existing sentence instead of replacing it."""
    ts = now_ts() if ts is None else ts
    return max(current_until, ts) + seconds


def now_ts() -> int:
    return int(time.time())


def is_jailed(row: dict, ts: int | None = None) -> bool:
    ts = now_ts() if ts is None else ts
    return row.get("jailed_until", 0) > ts


def jail_remaining(row: dict, ts: int | None = None) -> int:
    ts = now_ts() if ts is None else ts
    return max(0, row.get("jailed_until", 0) - ts)


def cooldown_remaining(row: dict, key: str, cooldown: int, ts: int | None = None) -> int:
    """Seconds left until ``row[key]`` + ``cooldown`` passes."""
    ts = now_ts() if ts is None else ts
    return max(0, int(row.get(key, 0)) + cooldown - ts)


def streak_after(last_claim: int, current_streak: int, window: int, ts: int | None = None) -> int:
    """1 if the previous daily was missed, current_streak + 1 otherwise."""
    ts = now_ts() if ts is None else ts
    if last_claim and ts - last_claim <= window:
        return current_streak + 1
    return 1

