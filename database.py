"""Async SQLite storage layer for the economy bot."""

import asyncio
import ctypes
import logging
import os
import shutil
import sqlite3
import time
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

import aiosqlite

import config
import mechanics

log = logging.getLogger("economy.db")

USER_COLUMNS = {
    "cash",
    "bank",
    "streak",
    "last_daily",
    "last_work",
    "last_gamble",
    "last_crime",
    "last_rob",
    "last_heist",
    "jailed_until",
    "jail_strikes",
    "luck_charges",
    "rigged_gamble",
    "last_fish",
    "bait_charges",
    "fish_jackpot",
}

NEW_USER_COLUMNS = {
    "rigged_gamble": "INTEGER NOT NULL DEFAULT 0",
    "last_fish": "INTEGER NOT NULL DEFAULT 0",
    "bait_charges": "INTEGER NOT NULL DEFAULT 0",
    "fish_jackpot": "INTEGER NOT NULL DEFAULT 0",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id      INTEGER PRIMARY KEY,
    cash         INTEGER NOT NULL DEFAULT 0,
    bank         INTEGER NOT NULL DEFAULT 0,
    streak       INTEGER NOT NULL DEFAULT 0,
    last_daily   INTEGER NOT NULL DEFAULT 0,
    last_work    INTEGER NOT NULL DEFAULT 0,
    last_gamble  INTEGER NOT NULL DEFAULT 0,
    last_crime   INTEGER NOT NULL DEFAULT 0,
    last_rob     INTEGER NOT NULL DEFAULT 0,
    last_heist   INTEGER NOT NULL DEFAULT 0,
    jailed_until INTEGER NOT NULL DEFAULT 0,
    jail_strikes INTEGER NOT NULL DEFAULT 0,
    luck_charges INTEGER NOT NULL DEFAULT 0,
    rigged_gamble INTEGER NOT NULL DEFAULT 0,
    last_fish    INTEGER NOT NULL DEFAULT 0,
    bait_charges INTEGER NOT NULL DEFAULT 0,
    fish_jackpot INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS inventory (
    user_id  INTEGER NOT NULL,
    item_id  TEXT    NOT NULL,
    qty      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, item_id)
);

CREATE TABLE IF NOT EXISTS auctions (
    id           INTEGER PRIMARY KEY,
    seller_id    INTEGER NOT NULL,
    channel_id   INTEGER NOT NULL,
    item_id      TEXT    NOT NULL,
    qty          INTEGER NOT NULL,
    starting_bid INTEGER NOT NULL,
    current_bid  INTEGER NOT NULL,
    bidder_id    INTEGER,
    ends_at      INTEGER NOT NULL,
    created_at   INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS weapon_state (
    user_id      INTEGER NOT NULL,
    item_id      TEXT    NOT NULL,
    uses         INTEGER NOT NULL DEFAULT 0,
    ammo         INTEGER NOT NULL DEFAULT 0,
    reload_until INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, item_id)
);

CREATE TABLE IF NOT EXISTS giveaways (
    id          INTEGER PRIMARY KEY,
    host_id     INTEGER NOT NULL,
    channel_id  INTEGER NOT NULL,
    message_id  INTEGER NOT NULL DEFAULT 0,
    kind        TEXT    NOT NULL,
    amount      INTEGER NOT NULL DEFAULT 0,
    item_id     TEXT    NOT NULL DEFAULT '',
    qty         INTEGER NOT NULL DEFAULT 0,
    prize_text  TEXT    NOT NULL DEFAULT '',
    winners     INTEGER NOT NULL DEFAULT 1,
    ends_at     INTEGER NOT NULL,
    created_at  INTEGER NOT NULL,
    status      TEXT    NOT NULL DEFAULT 'open'
);

CREATE TABLE IF NOT EXISTS giveaway_entries (
    giveaway_id INTEGER NOT NULL,
    user_id     INTEGER NOT NULL,
    entered_at  INTEGER NOT NULL,
    PRIMARY KEY (giveaway_id, user_id)
);
"""

LEGACY_MERGE = """
CREATE TABLE users_merged (
    user_id      INTEGER PRIMARY KEY,
    cash         INTEGER NOT NULL DEFAULT 0,
    bank         INTEGER NOT NULL DEFAULT 0,
    streak       INTEGER NOT NULL DEFAULT 0,
    last_daily   INTEGER NOT NULL DEFAULT 0,
    last_work    INTEGER NOT NULL DEFAULT 0,
    last_gamble  INTEGER NOT NULL DEFAULT 0,
    last_crime   INTEGER NOT NULL DEFAULT 0,
    last_rob     INTEGER NOT NULL DEFAULT 0,
    last_heist   INTEGER NOT NULL DEFAULT 0,
    jailed_until INTEGER NOT NULL DEFAULT 0,
    jail_strikes INTEGER NOT NULL DEFAULT 0,
    luck_charges INTEGER NOT NULL DEFAULT 0
);

INSERT INTO users_merged (
    user_id, cash, bank, streak, last_daily, last_work, last_gamble,
    last_crime, last_rob, last_heist, jailed_until, jail_strikes, luck_charges
)
SELECT
    user_id,
    SUM(cash),
    SUM(bank),
    MAX(streak),
    MAX(last_daily),
    MAX(last_work),
    MAX(last_gamble),
    MAX(last_crime),
    MAX(last_rob),
    MAX(last_heist),
    MAX(jailed_until),
    MAX(jail_strikes),
    SUM(luck_charges)
FROM users
GROUP BY user_id;

CREATE TABLE inventory_merged (
    user_id  INTEGER NOT NULL,
    item_id  TEXT    NOT NULL,
    qty      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, item_id)
);

INSERT INTO inventory_merged (user_id, item_id, qty)
SELECT user_id, item_id, SUM(qty)
FROM inventory
GROUP BY user_id, item_id;

DROP TABLE users;
ALTER TABLE users_merged RENAME TO users;
DROP TABLE inventory;
ALTER TABLE inventory_merged RENAME TO inventory;
"""


def now() -> int:
    return int(time.time())


DRIVE_KINDS = {
    2: "Removable storage (USB stick or memory card)",
    3: "Fixed mass storage (internal hard drive or SSD)",
    4: "Network storage (mapped drive)",
    5: "CD or DVD drive",
    6: "RAM disk",
}


def storage_kind(root: str) -> str:
    """What kind of device holds the file, without spelling out where it is."""
    if os.name != "nt":
        return "Local filesystem"
    drive = os.path.splitdrive(os.path.abspath(root))[0]
    if not drive:
        return "Local filesystem"
    kind = ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(f"{drive}\\"))
    return DRIVE_KINDS.get(int(kind), "Unknown storage")


class Database:
    def __init__(self, path: str = config.DB_PATH) -> None:
        self.path = path
        self._db: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    async def connect(self) -> None:
        self._backup_legacy_file()
        self._db = await aiosqlite.connect(self.path)
        self._db.row_factory = sqlite3.Row
        await self._db.executescript(SCHEMA)
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._merge_legacy_wallets()
        await self._ensure_user_columns()
        await self._db.commit()

    def _backup_legacy_file(self) -> None:
        """Keep a one-off copy of the file before the old layout is rewritten."""
        if not os.path.exists(self.path):
            return
        backup = f"{self.path}.bak"
        conn = sqlite3.connect(self.path)
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
        except sqlite3.Error:
            return
        finally:
            conn.close()
        if "guild_id" in columns and not os.path.exists(backup):
            shutil.copy2(self.path, backup)
            log.info("Backed up the old database to %s", backup)

    async def _merge_legacy_wallets(self) -> None:
        """Collapse old per-server rows into a single wallet per user."""
        cursor = await self.db.execute("PRAGMA table_info(users)")
        columns = {row[1] for row in await cursor.fetchall()}
        await cursor.close()
        if "guild_id" not in columns:
            return
        await self.db.executescript(LEGACY_MERGE)
        log.info("Merged legacy per-server wallets into one global wallet per user")

    async def _ensure_user_columns(self) -> None:
        """Give a users table written before a column existed that column."""
        cursor = await self.db.execute("PRAGMA table_info(users)")
        columns = {row[1] for row in await cursor.fetchall()}
        await cursor.close()
        for name, ddl in NEW_USER_COLUMNS.items():
            if name not in columns:
                await self.db.execute(f"ALTER TABLE users ADD COLUMN {name} {ddl}")
                log.info("Added the users.%s column", name)

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    @property
    def db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("Database is not connected. Call connect() first.")
        return self._db

    async def _execute(self, sql: str, params: Iterable[Any] = ()) -> None:
        async with self._lock:
            await self.db.execute(sql, tuple(params))
            await self.db.commit()

    async def _fetchone(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
        async with self._lock:
            cursor = await self.db.execute(sql, tuple(params))
            row = await cursor.fetchone()
            await cursor.close()
        return row

    async def _fetchall(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        async with self._lock:
            cursor = await self.db.execute(sql, tuple(params))
            rows = await cursor.fetchall()
            await cursor.close()
        return rows

    async def get_user(self, user_id: int) -> dict[str, int]:
        """Fetch a wallet, creating it with the starting balance on first use.

        Also finalises an expired jail sentence (served time costs one strike).
        """
        row = await self._fetchone("SELECT * FROM users WHERE user_id = ?", (user_id,))
        if row is None:
            await self._execute(
                "INSERT INTO users (user_id, cash, bank) VALUES (?, ?, ?)",
                (user_id, config.STARTING_CASH, 0),
            )
            row = await self._fetchone("SELECT * FROM users WHERE user_id = ?", (user_id,))
        assert row is not None
        data = dict(row)

        ts = now()
        if 0 < data["jailed_until"] <= ts:
            data["jailed_until"] = 0
            data["jail_strikes"] = max(0, data["jail_strikes"] - 1)
            await self.update_user(user_id, jailed_until=0, jail_strikes=data["jail_strikes"])
        return data

    async def update_user(self, user_id: int, **fields: int) -> None:
        bad = set(fields) - USER_COLUMNS
        if bad:
            raise ValueError(f"Unknown user columns: {sorted(bad)}")
        if not fields:
            return
        assignments = ", ".join(f"{key} = ?" for key in fields)
        values = list(fields.values()) + [user_id]
        await self._execute(f"UPDATE users SET {assignments} WHERE user_id = ?", values)

    async def adjust(
        self,
        user_id: int,
        cash: int = 0,
        bank: int = 0,
        **extra: int,
    ) -> dict[str, int]:
        """Apply cash/bank deltas atomically and refuse to go below zero."""
        bad = set(extra) - USER_COLUMNS
        if bad:
            raise ValueError(f"Unknown user columns: {sorted(bad)}")
        async with self._lock:
            row = await self._fetchone_nowait("SELECT * FROM users WHERE user_id = ?", (user_id,))
            if row is None:
                await self.db.execute(
                    "INSERT INTO users (user_id, cash, bank) VALUES (?, ?, ?)",
                    (user_id, config.STARTING_CASH, 0),
                )
                row = await self._fetchone_nowait("SELECT * FROM users WHERE user_id = ?", (user_id,))
            assert row is not None
            data = dict(row)
            new_cash = data["cash"] + cash
            new_bank = data["bank"] + bank
            if new_cash < 0 or new_bank < 0:
                raise ValueError("balance_underflow")
            data["cash"] = new_cash
            data["bank"] = new_bank
            data.update({k: v for k, v in extra.items()})

            assignments = ", ".join(f"{key} = ?" for key in data if key != "user_id")
            values = [data[key] for key in data if key != "user_id"] + [user_id]
            await self.db.execute(f"UPDATE users SET {assignments} WHERE user_id = ?", values)
            await self.db.commit()
            return data

    async def _fetchone_nowait(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
        cursor = await self.db.execute(sql, tuple(params))
        row = await cursor.fetchone()
        await cursor.close()
        return row

    async def transfer(self, from_id: int, to_id: int, amount: int) -> None:
        """Move coins between two wallets atomically."""
        if amount <= 0:
            raise ValueError("amount_must_be_positive")
        if from_id == to_id:
            raise ValueError("cannot_pay_yourself")
        # Make sure both wallets exist before taking the write lock.
        await self.get_user(from_id)
        await self.get_user(to_id)
        async with self._lock:
            rows = await self.db.execute(
                "SELECT user_id, cash FROM users WHERE user_id IN (?, ?)",
                (from_id, to_id),
            )
            balances = {r[0]: r[1] for r in await rows.fetchall()}
            if balances.get(from_id, 0) < amount:
                raise ValueError("balance_underflow")
            await self.db.execute("UPDATE users SET cash = cash - ? WHERE user_id = ?", (amount, from_id))
            await self.db.execute("UPDATE users SET cash = cash + ? WHERE user_id = ?", (amount, to_id))
            await self.db.commit()

    async def leaderboard(self, limit: int = config.LEADERBOARD_SIZE) -> list[dict[str, int]]:
        rows = await self._fetchall(
            "SELECT user_id, cash, bank, (cash + bank) AS net "
            "FROM users ORDER BY net DESC LIMIT ?",
            (limit,),
        )
        return [dict(row) for row in rows]

    async def seed_users(self, user_ids: Iterable[int]) -> list[int]:
        """Create starting wallets for anyone who does not have one yet.

        Returns the ids that were actually created, so callers can log them.
        """
        wanted = list(dict.fromkeys(user_ids))
        if not wanted:
            return []
        async with self._lock:
            cursor = await self.db.execute("SELECT user_id FROM users")
            existing = {row[0] for row in await cursor.fetchall()}
            await cursor.close()
            missing = [user_id for user_id in wanted if user_id not in existing]
            if missing:
                await self.db.executemany(
                    "INSERT INTO users (user_id, cash, bank) VALUES (?, ?, 0)",
                    [(user_id, config.STARTING_CASH) for user_id in missing],
                )
                await self.db.commit()
            return missing

    async def get_inventory(self, user_id: int) -> dict[str, int]:
        rows = await self._fetchall("SELECT item_id, qty FROM inventory WHERE user_id = ?", (user_id,))
        return {row["item_id"]: row["qty"] for row in rows if row["qty"] > 0}

    async def get_item_qty(self, user_id: int, item_id: str) -> int:
        row = await self._fetchone(
            "SELECT qty FROM inventory WHERE user_id = ? AND item_id = ?",
            (user_id, item_id),
        )
        return int(row["qty"]) if row else 0

    async def add_item(self, user_id: int, item_id: str, qty: int = 1) -> None:
        await self._execute(
            "INSERT INTO inventory (user_id, item_id, qty) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id, item_id) DO UPDATE SET qty = qty + excluded.qty",
            (user_id, item_id, qty),
        )

    async def remove_item(self, user_id: int, item_id: str, qty: int = 1) -> bool:
        """Consume items; returns False (and changes nothing) if not enough are owned."""
        async with self._lock:
            row = await self._fetchone_nowait(
                "SELECT qty FROM inventory WHERE user_id = ? AND item_id = ?",
                (user_id, item_id),
            )
            owned = int(row["qty"]) if row else 0
            if owned < qty:
                return False
            if owned == qty:
                await self.db.execute(
                    "DELETE FROM inventory WHERE user_id = ? AND item_id = ?",
                    (user_id, item_id),
                )
            else:
                await self.db.execute(
                    "UPDATE inventory SET qty = qty - ? WHERE user_id = ? AND item_id = ?",
                    (qty, user_id, item_id),
                )
            await self.db.commit()
            return True

    async def clear_inventory(self, user_id: int) -> int:
        """Delete every item a user owns; returns how many rows were removed."""
        async with self._lock:
            cursor = await self.db.execute("DELETE FROM inventory WHERE user_id = ?", (user_id,))
            await self.db.commit()
            return cursor.rowcount

    # ---------------------------------------------------------------- weapons

    async def weapon_state(self, user_id: int, item_id: str) -> dict[str, int]:
        """Wear, ammo and reload clock for a weapon, with defaults for new owners."""
        async with self._lock:
            data = await self._weapon_row_nowait(user_id, item_id)
        if data["reload_until"] and data["reload_until"] <= now():
            data["ammo"] = mechanics.AK47_AMMO
            data["reload_until"] = 0
        return data

    async def fire_weapon(self, user_id: int, rng=mechanics.DEFAULT_RNG) -> dict[str, Any]:
        """Spend a shot from the best loaded weapon in the inventory.

        Returns the chance bonus it granted plus what became of it.
        """
        idle = {"item_id": "", "name": "", "bonus": 0.0, "broke": False, "reloading": False}
        async with self._lock:
            cursor = await self.db.execute(
                "SELECT item_id FROM inventory WHERE user_id = ? AND item_id IN (?, ?)",
                (user_id, mechanics.AK47_ID, mechanics.GLOCK_18_ID),
            )
            owned = {row[0] for row in await cursor.fetchall()}
            await cursor.close()
            current = now()
            ak_reloading = False

            if mechanics.AK47_ID in owned:
                state = await self._weapon_row_nowait(user_id, mechanics.AK47_ID)
                if state["reload_until"] and state["reload_until"] <= current:
                    state["ammo"] = mechanics.AK47_AMMO
                    state["reload_until"] = 0
                if state["reload_until"] == 0 and state["ammo"] > 0:
                    state["ammo"] -= 1
                    if state["ammo"] <= 0:
                        state["reload_until"] = current + mechanics.AK47_RELOAD
                    await self._save_weapon_nowait(user_id, mechanics.AK47_ID, state)
                    await self.db.commit()
                    return {
                        "item_id": mechanics.AK47_ID,
                        "name": "AK-47",
                        "bonus": mechanics.AK47_BONUS,
                        "broke": False,
                        "reloading": False,
                    }
                ak_reloading = True

            if mechanics.GLOCK_18_ID in owned:
                state = await self._weapon_row_nowait(user_id, mechanics.GLOCK_18_ID)
                shot = state["uses"] + 1
                broke = rng.random() < mechanics.glock_break_chance(shot)
                if broke:
                    await self._give_items_nowait(user_id, mechanics.GLOCK_18_ID, -1)
                state["uses"] = 0 if broke else shot
                await self._save_weapon_nowait(user_id, mechanics.GLOCK_18_ID, state)
                await self.db.commit()
                return {
                    "item_id": mechanics.GLOCK_18_ID,
                    "name": "Glock 18",
                    "bonus": mechanics.GLOCK_18_BONUS,
                    "broke": broke,
                    "reloading": False,
                }

            if ak_reloading:
                return {**idle, "name": "AK-47", "reloading": True}
            return idle

    async def _weapon_row_nowait(self, user_id: int, item_id: str) -> dict[str, int]:
        row = await self._fetchone_nowait(
            "SELECT uses, ammo, reload_until FROM weapon_state WHERE user_id = ? AND item_id = ?",
            (user_id, item_id),
        )
        if row is None:
            return {
                "uses": 0,
                "ammo": mechanics.AK47_AMMO if item_id == mechanics.AK47_ID else 0,
                "reload_until": 0,
            }
        return {"uses": int(row["uses"]), "ammo": int(row["ammo"]), "reload_until": int(row["reload_until"])}

    async def _save_weapon_nowait(self, user_id: int, item_id: str, state: dict[str, int]) -> None:
        await self.db.execute(
            "INSERT INTO weapon_state (user_id, item_id, uses, ammo, reload_until) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(user_id, item_id) DO UPDATE SET uses = excluded.uses, ammo = excluded.ammo, "
            "reload_until = excluded.reload_until",
            (user_id, item_id, state["uses"], state["ammo"], state["reload_until"]),
        )

    # ---------------------------------------------------------------- auctions

    async def create_auction(
        self,
        seller_id: int,
        channel_id: int,
        item_id: str,
        qty: int,
        starting_bid: int,
        ends_at: int,
    ) -> dict[str, Any]:
        """Take the items out of the seller's inventory and list them."""
        async with self._lock:
            row = await self._fetchone_nowait(
                "SELECT qty FROM inventory WHERE user_id = ? AND item_id = ?",
                (seller_id, item_id),
            )
            owned = int(row["qty"]) if row else 0
            if owned < qty:
                raise ValueError(f"You only have {owned} of those.")
            await self._give_items_nowait(seller_id, item_id, -qty)
            cursor = await self.db.execute(
                "INSERT INTO auctions (seller_id, channel_id, item_id, qty, starting_bid, current_bid, ends_at, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (seller_id, channel_id, item_id, qty, starting_bid, starting_bid, ends_at, now()),
            )
            auction_id = cursor.lastrowid
            await self.db.commit()
            created = await self._fetchone_nowait("SELECT * FROM auctions WHERE id = ?", (auction_id,))
        assert created is not None
        return dict(created)

    async def get_auction(self, auction_id: int) -> dict[str, Any] | None:
        row = await self._fetchone("SELECT * FROM auctions WHERE id = ?", (auction_id,))
        return dict(row) if row else None

    async def active_auctions(self) -> list[dict[str, Any]]:
        rows = await self._fetchall("SELECT * FROM auctions ORDER BY ends_at, id")
        return [dict(row) for row in rows]

    async def bid_auction(self, auction_id: int, bidder_id: int, amount: int) -> dict[str, Any]:
        """Place a bid: the coins are taken now and refunded if outbid."""
        await self.get_user(bidder_id)
        async with self._lock:
            row = await self._fetchone_nowait("SELECT * FROM auctions WHERE id = ?", (auction_id,))
            if row is None:
                raise ValueError("That auction doesn't exist.")
            auction = dict(row)
            if auction["ends_at"] <= now():
                raise ValueError("That auction has already closed.")
            if auction["seller_id"] == bidder_id:
                raise ValueError("You can't bid on your own auction.")
            required = auction["starting_bid"] if auction["bidder_id"] is None else auction["current_bid"] + 1
            if amount < required:
                raise ValueError(f"You need at least {required:,} buebs to take the lead.")

            previous_bidder = auction["bidder_id"]
            previous_bid = auction["current_bid"] if previous_bidder is not None else 0
            wallet = await self._fetchone_nowait("SELECT cash FROM users WHERE user_id = ?", (bidder_id,))
            cash = int(wallet["cash"]) if wallet else 0
            held = previous_bid if previous_bidder == bidder_id else 0
            if cash + held < amount:
                raise ValueError(f"You only have {cash + held:,} buebs.")

            if previous_bidder is not None:
                await self.db.execute(
                    "UPDATE users SET cash = cash + ? WHERE user_id = ?",
                    (previous_bid, previous_bidder),
                )
            await self.db.execute("UPDATE users SET cash = cash - ? WHERE user_id = ?", (amount, bidder_id))
            await self.db.execute(
                "UPDATE auctions SET current_bid = ?, bidder_id = ? WHERE id = ?",
                (amount, bidder_id, auction_id),
            )
            await self.db.commit()
            updated = await self._fetchone_nowait("SELECT * FROM auctions WHERE id = ?", (auction_id,))
        assert updated is not None
        return dict(updated)

    async def cancel_auction(self, auction_id: int, user_id: int) -> dict[str, Any]:
        """Seller-only cancellation, allowed while there are no bids."""
        async with self._lock:
            row = await self._fetchone_nowait("SELECT * FROM auctions WHERE id = ?", (auction_id,))
            if row is None:
                raise ValueError("That auction doesn't exist.")
            auction = dict(row)
            if auction["seller_id"] != user_id:
                raise ValueError("That auction isn't yours.")
            if auction["bidder_id"] is not None:
                raise ValueError("Someone already bid - cancelling now would strand their buebs.")
            await self.db.execute("DELETE FROM auctions WHERE id = ?", (auction_id,))
            await self._give_items_nowait(auction["seller_id"], auction["item_id"], auction["qty"])
            await self.db.commit()
        return auction

    async def due_auctions(self, ts: int) -> list[dict[str, Any]]:
        rows = await self._fetchall("SELECT * FROM auctions WHERE ends_at <= ? ORDER BY ends_at, id", (ts,))
        return [dict(row) for row in rows]

    async def settle_auction(self, auction_id: int) -> dict[str, Any] | None:
        """Close a finished auction: hand over the coins and the item."""
        auction = await self.get_auction(auction_id)
        if auction is None or auction["ends_at"] > now():
            return None
        await self.get_user(auction["seller_id"])
        async with self._lock:
            row = await self._fetchone_nowait("SELECT * FROM auctions WHERE id = ?", (auction_id,))
            if row is None:
                return None
            auction = dict(row)
            if auction["ends_at"] > now():
                return None
            await self.db.execute("DELETE FROM auctions WHERE id = ?", (auction_id,))
            winner_id = auction["bidder_id"]
            if winner_id is not None:
                await self.db.execute(
                    "UPDATE users SET cash = cash + ? WHERE user_id = ?",
                    (auction["current_bid"], auction["seller_id"]),
                )
                await self._give_items_nowait(winner_id, auction["item_id"], auction["qty"])
            else:
                await self._give_items_nowait(auction["seller_id"], auction["item_id"], auction["qty"])
            await self.db.commit()
        return auction

    async def _give_items_nowait(self, user_id: int, item_id: str, qty: int) -> None:
        if qty < 0:
            needed = -qty
            row = await self._fetchone_nowait(
                "SELECT qty FROM inventory WHERE user_id = ? AND item_id = ?",
                (user_id, item_id),
            )
            owned = int(row["qty"]) if row else 0
            if owned <= needed:
                await self.db.execute(
                    "DELETE FROM inventory WHERE user_id = ? AND item_id = ?",
                    (user_id, item_id),
                )
            else:
                await self.db.execute(
                    "UPDATE inventory SET qty = qty - ? WHERE user_id = ? AND item_id = ?",
                    (needed, user_id, item_id),
                )
            return
        await self.db.execute(
            "INSERT INTO inventory (user_id, item_id, qty) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id, item_id) DO UPDATE SET qty = qty + excluded.qty",
            (user_id, item_id, qty),
        )

    # ------------------------------------------------------------- giveaways

    async def create_giveaway(
        self,
        host_id: int,
        channel_id: int,
        kind: str,
        *,
        amount: int = 0,
        item_id: str = "",
        qty: int = 0,
        prize_text: str = "",
        winners: int = 1,
        ends_at: int,
    ) -> dict[str, Any]:
        """Take the prize out of the host's wallet and open the raffle."""
        if kind not in {"coins", "item", "custom"}:
            raise ValueError("That isn't a prize the bot knows how to hand over.")
        await self.get_user(host_id)
        async with self._lock:
            if kind == "coins":
                wallet = await self._fetchone_nowait("SELECT cash FROM users WHERE user_id = ?", (host_id,))
                cash = int(wallet["cash"]) if wallet else 0
                if cash < amount:
                    raise ValueError(f"That costs {amount:,} {config.CURRENCY} - you only have {cash:,}.")
                await self.db.execute(
                    "UPDATE users SET cash = cash - ? WHERE user_id = ?", (amount, host_id)
                )
            elif kind == "item":
                row = await self._fetchone_nowait(
                    "SELECT qty FROM inventory WHERE user_id = ? AND item_id = ?",
                    (host_id, item_id),
                )
                owned = int(row["qty"]) if row else 0
                if owned < qty:
                    raise ValueError(f"You only have {owned} of those.")
                await self._give_items_nowait(host_id, item_id, -qty)
            cursor = await self.db.execute(
                "INSERT INTO giveaways (host_id, channel_id, kind, amount, item_id, qty, prize_text, "
                "winners, ends_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (host_id, channel_id, kind, amount, item_id, qty, prize_text, winners, ends_at, now()),
            )
            giveaway_id = cursor.lastrowid
            await self.db.commit()
            created = await self._fetchone_nowait("SELECT * FROM giveaways WHERE id = ?", (giveaway_id,))
        assert created is not None
        return dict(created)

    async def get_giveaway(self, giveaway_id: int) -> dict[str, Any] | None:
        row = await self._fetchone("SELECT * FROM giveaways WHERE id = ?", (giveaway_id,))
        return dict(row) if row else None

    async def open_giveaways(self) -> list[dict[str, Any]]:
        rows = await self._fetchall("SELECT * FROM giveaways WHERE status = 'open' ORDER BY ends_at, id")
        return [dict(row) for row in rows]

    async def due_giveaways(self, ts: int) -> list[dict[str, Any]]:
        rows = await self._fetchall(
            "SELECT * FROM giveaways WHERE status = 'open' AND ends_at <= ? ORDER BY ends_at, id",
            (ts,),
        )
        return [dict(row) for row in rows]

    async def set_giveaway_message(self, giveaway_id: int, message_id: int) -> None:
        await self._execute("UPDATE giveaways SET message_id = ? WHERE id = ?", (message_id, giveaway_id))

    async def giveaway_by_message(self, message_id: int) -> dict[str, Any] | None:
        """The open giveaway announced in that message, if any - what the button looks up."""
        row = await self._fetchone(
            "SELECT * FROM giveaways WHERE message_id = ? AND status = 'open'", (message_id,)
        )
        return dict(row) if row else None

    async def giveaway_entries(self, giveaway_id: int) -> list[int]:
        rows = await self._fetchall(
            "SELECT user_id FROM giveaway_entries WHERE giveaway_id = ? ORDER BY entered_at, user_id",
            (giveaway_id,),
        )
        return [int(row["user_id"]) for row in rows]

    async def enter_giveaway(self, giveaway_id: int, user_id: int) -> int:
        """Add an entrant and return the new entry count."""
        async with self._lock:
            row = await self._fetchone_nowait("SELECT * FROM giveaways WHERE id = ?", (giveaway_id,))
            if row is None or row["status"] != "open":
                raise ValueError("That giveaway is over.")
            if row["ends_at"] <= now():
                raise ValueError("That giveaway has already been drawn.")
            taken = await self._fetchone_nowait(
                "SELECT 1 FROM giveaway_entries WHERE giveaway_id = ? AND user_id = ?",
                (giveaway_id, user_id),
            )
            if taken is not None:
                raise ValueError("You're already in that giveaway.")
            await self.db.execute(
                "INSERT INTO giveaway_entries (giveaway_id, user_id, entered_at) VALUES (?, ?, ?)",
                (giveaway_id, user_id, now()),
            )
            cursor = await self.db.execute(
                "SELECT COUNT(*) FROM giveaway_entries WHERE giveaway_id = ?", (giveaway_id,)
            )
            count = int((await cursor.fetchone())[0])
            await cursor.close()
            await self.db.commit()
        return count

    async def cancel_giveaway(self, giveaway_id: int, user_id: int) -> dict[str, Any]:
        """Host-only cancellation: the escrowed prize goes straight back."""
        async with self._lock:
            row = await self._fetchone_nowait("SELECT * FROM giveaways WHERE id = ?", (giveaway_id,))
            if row is None:
                raise ValueError("That giveaway doesn't exist.")
            giveaway = dict(row)
            if giveaway["status"] != "open":
                raise ValueError("That giveaway has already ended.")
            if giveaway["host_id"] != user_id:
                raise ValueError("That giveaway isn't yours.")
            await self._refund_giveaway_nowait(giveaway)
            await self.db.execute(
                "DELETE FROM giveaway_entries WHERE giveaway_id = ?", (giveaway_id,)
            )
            await self.db.execute("DELETE FROM giveaways WHERE id = ?", (giveaway_id,))
            await self.db.commit()
        return giveaway

    async def draw_giveaway(self, giveaway_id: int, winners: Iterable[int]) -> dict[str, Any] | None:
        """Hand the prize to the picked winners and close the raffle."""
        picked = list(dict.fromkeys(winners))
        for user_id in picked:
            await self.get_user(user_id)
        async with self._lock:
            row = await self._fetchone_nowait("SELECT * FROM giveaways WHERE id = ?", (giveaway_id,))
            if row is None:
                return None
            giveaway = dict(row)
            if giveaway["status"] != "open" or giveaway["ends_at"] > now():
                return None
            await self.db.execute(
                "DELETE FROM giveaway_entries WHERE giveaway_id = ?", (giveaway_id,)
            )
            await self.db.execute(
                "UPDATE giveaways SET status = 'drawn' WHERE id = ?", (giveaway_id,)
            )
            giveaway["status"] = "drawn"
            if not picked:
                await self._refund_giveaway_nowait(giveaway)
            elif giveaway["kind"] == "coins":
                share, remainder = divmod(giveaway["amount"], len(picked))
                for user_id in picked:
                    await self.db.execute(
                        "UPDATE users SET cash = cash + ? WHERE user_id = ?", (share, user_id)
                    )
                if remainder:
                    await self.db.execute(
                        "UPDATE users SET cash = cash + ? WHERE user_id = ?",
                        (remainder, giveaway["host_id"]),
                    )
            elif giveaway["kind"] == "item":
                share, remainder = divmod(giveaway["qty"], len(picked))
                for user_id in picked:
                    await self._give_items_nowait(user_id, giveaway["item_id"], share)
                if remainder:
                    await self._give_items_nowait(
                        giveaway["host_id"], giveaway["item_id"], remainder
                    )
            await self.db.commit()
        return giveaway

    async def _refund_giveaway_nowait(self, giveaway: dict[str, Any]) -> None:
        """Hand an escrowed prize back to the host - call it inside the lock."""
        if giveaway["kind"] == "coins" and giveaway["amount"]:
            await self.db.execute(
                "UPDATE users SET cash = cash + ? WHERE user_id = ?",
                (giveaway["amount"], giveaway["host_id"]),
            )
        elif giveaway["kind"] == "item" and giveaway["qty"]:
            await self._give_items_nowait(
                giveaway["host_id"], giveaway["item_id"], giveaway["qty"]
            )

    # ------------------------------------------------------------- diagnostics

    async def probe(
        self,
        rounds: int = 10,
        on_step: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        """Write, read and delete probe rows, timing every step.

        ``on_step`` is awaited with the results collected so far before the run
        starts and after each of the three phases, so a caller can show progress.
        """
        progress: dict[str, Any] = {
            "rounds": rounds,
            "write_ms": None,
            "read_ms": None,
            "delete_ms": None,
            "round_trip": None,
            "cleared": None,
        }
        if on_step is not None:
            await on_step(progress)

        await self._execute(
            "CREATE TABLE IF NOT EXISTS db_check (slot INTEGER PRIMARY KEY, value TEXT NOT NULL)"
        )
        payload = f"probe-{now()}"

        started = time.perf_counter()
        for slot in range(rounds):
            await self._execute(
                "INSERT OR REPLACE INTO db_check (slot, value) VALUES (?, ?)",
                (slot, payload),
            )
        progress["write_ms"] = (time.perf_counter() - started) * 1000 / rounds
        if on_step is not None:
            await on_step(progress)

        started = time.perf_counter()
        seen = []
        for slot in range(rounds):
            row = await self._fetchone("SELECT value FROM db_check WHERE slot = ?", (slot,))
            seen.append(None if row is None else row["value"])
        progress["read_ms"] = (time.perf_counter() - started) * 1000 / rounds
        progress["round_trip"] = len(seen) == rounds and all(value == payload for value in seen)
        if on_step is not None:
            await on_step(progress)

        started = time.perf_counter()
        for slot in range(rounds):
            await self._execute("DELETE FROM db_check WHERE slot = ?", (slot,))
        progress["delete_ms"] = (time.perf_counter() - started) * 1000 / rounds

        left = await self._fetchone("SELECT COUNT(*) AS slots FROM db_check")
        progress["cleared"] = left is not None and int(left["slots"]) == 0
        if on_step is not None:
            await on_step(progress)
        return progress

    def location(self) -> dict[str, Any]:
        """What the file sits on and how much room it has - never the folder it lives in."""
        absolute = os.path.abspath(self.path)
        drive, _ = os.path.splitdrive(absolute)
        root = f"{drive}\\" if drive else (os.path.dirname(absolute) or os.curdir)
        try:
            size = os.path.getsize(absolute)
        except OSError:
            size = 0
        free = total = None
        try:
            usage = shutil.disk_usage(root)
        except OSError:
            pass
        else:
            free, total = usage.free, usage.total
        return {
            "kind": storage_kind(root),
            "drive": drive,
            "size": size,
            "free": free,
            "total": total,
        }
