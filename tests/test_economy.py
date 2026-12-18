"""Tests for the pure game math and the SQLite layer.

Run from the project root:  python -m unittest discover -s tests -v
"""

import random
import sqlite3
import tempfile
import unittest
from pathlib import Path

import config
import mechanics
import utils
from database import Database


class _SequenceRng:
    """Hands back scripted rolls, then defaults to a roll that never breaks anything."""

    def __init__(self, rolls) -> None:
        self._rolls = iter(rolls)

    def random(self) -> float:
        return next(self._rolls, 1.0)


class MechanicsTests(unittest.TestCase):
    def test_daily_payout_range_and_streak(self):
        rng = random.Random(1)
        for streak in (0, 3, 100):
            for _ in range(50):
                payout = mechanics.daily_payout(streak, rng)
                low = mechanics.DAILY_BASE[0]
                high = mechanics.DAILY_BASE[1] + min(streak, config.DAILY_STREAK_CAP) * config.DAILY_STREAK_BONUS
                self.assertGreaterEqual(payout, low)
                self.assertLessEqual(payout, high)

    def test_work_payout_shape(self):
        rng = random.Random(2)
        seen = set()
        for _ in range(200):
            title, payout, paid = mechanics.work_payout(rng)
            self.assertIsInstance(title, str)
            self.assertGreaterEqual(payout, 0)
            self.assertIsInstance(paid, bool)
            if paid:
                self.assertGreater(payout, 0)
            seen.add(title)
        self.assertGreater(len(seen), 1)

    def test_gamble_outcomes(self):
        # unlucky: nothing below the win threshold
        self.assertEqual(mechanics.gamble_payout(100, 46), (0, "lose"))
        self.assertEqual(mechanics.gamble_payout(100, 45), (200, "win"))
        self.assertEqual(mechanics.gamble_payout(100, 3), (500, "jackpot"))
        self.assertEqual(mechanics.gamble_payout(100, 1), (500, "jackpot"))
        # lucky charm widens both thresholds
        self.assertEqual(mechanics.gamble_payout(100, 46, luck=True), (200, "win"))
        self.assertEqual(mechanics.gamble_payout(100, 55, luck=True), (200, "win"))
        self.assertEqual(mechanics.gamble_payout(100, 56, luck=True), (0, "lose"))
        self.assertEqual(mechanics.gamble_payout(100, 5, luck=True), (500, "jackpot"))

    def test_gamble_expected_value_is_house_favoured(self):
        """A flat bet should lose money in the long run (small house edge)."""
        rng = random.Random(7)
        stake = 100
        total = 0
        trials = 200_000
        for _ in range(trials):
            roll = mechanics.gamble_roll(rng)
            payout, _ = mechanics.gamble_payout(stake, roll)
            total += payout - stake
        self.assertLess(total / trials, 0)

    def test_rob_chance_bounds(self):
        broke_vs_broke = mechanics.rob_chance(500, 0, 500, 0, False)
        self.assertAlmostEqual(broke_vs_broke, 0.50)
        self.assertGreater(mechanics.rob_chance(0, 0, 9999, 0, True), broke_vs_broke)
        self.assertLess(mechanics.rob_chance(100, 0, 100_000, 0, False), broke_vs_broke)
        # clamped at the floor and ceiling
        self.assertGreaterEqual(mechanics.rob_chance(10, 0, 1_000_000, 0, False), mechanics.ROB_CHANCE_FLOOR)
        self.assertLessEqual(mechanics.rob_chance(1_000_000, 0, 10, 0, True), mechanics.ROB_CHANCE_CEILING)

    def test_rob_take_is_a_slice_of_the_wallet(self):
        rng = random.Random(3)
        for _ in range(200):
            take = mechanics.rob_take(1000, rng)
            self.assertGreaterEqual(take, 1000 * mechanics.ROB_TAKE_MIN)
            self.assertLessEqual(take, 1000 * mechanics.ROB_TAKE_MAX)
        self.assertEqual(mechanics.rob_take(0, rng), 0)

    def test_rob_fail_penalties_scale_with_cash(self):
        rng = random.Random(4)
        fine = mechanics.rob_fail_fine(1000, rng)
        self.assertGreaterEqual(fine, 100)
        self.assertLessEqual(fine, 200)
        self.assertEqual(mechanics.rob_fail_fine(0, rng), 0)
        self.assertTrue(mechanics.ROB_FAIL_JAIL[0] <= mechanics.rob_fail_jail(rng) <= mechanics.ROB_FAIL_JAIL[1])

    def test_crime_and_heist_outcomes(self):
        rng = random.Random(5)
        for key in mechanics.CRIMES:
            for _ in range(100):
                result = mechanics.crime_outcome(key, rng)
                self.assertIn("success", result)
                self.assertEqual(set(result), {"success", "payout", "fine", "jail"})
                if result["success"]:
                    self.assertGreater(result["payout"], 0)
                    self.assertEqual(result["fine"], 0)
                else:
                    self.assertGreater(result["fine"], 0)
                    self.assertGreater(result["jail"], 0)
        for key in mechanics.HEISTS:
            result = mechanics.heist_outcome(key, rng)
            self.assertIn("payout", result)

    def test_glock_break_ramp(self):
        for shot in (0, 1, 2):
            self.assertEqual(mechanics.glock_break_chance(shot), 0.0)
        self.assertAlmostEqual(mechanics.glock_break_chance(3), 0.25)
        self.assertAlmostEqual(mechanics.glock_break_chance(4), 0.50)
        self.assertAlmostEqual(mechanics.glock_break_chance(5), 0.75)
        self.assertAlmostEqual(mechanics.glock_break_chance(6), 1.0)
        self.assertAlmostEqual(mechanics.glock_break_chance(7), 1.0)
        self.assertIn("3rd shot 25%", mechanics.break_ramp_text())
        self.assertIn("6th shot 100%", mechanics.break_ramp_text())

    def test_weapon_bonus_forces_success_and_lifts_rob_chance(self):
        rng = random.Random(9)
        for key in mechanics.CRIMES:
            for _ in range(30):
                self.assertTrue(mechanics.crime_outcome(key, rng, bonus=1.0)["success"])
        for key in mechanics.HEISTS:
            for _ in range(30):
                self.assertTrue(mechanics.heist_outcome(key, rng, bonus=1.0)["success"])

        plain = mechanics.rob_chance(500, 0, 500, 0, False)
        boosted = mechanics.rob_chance(500, 0, 500, 0, False, bonus=mechanics.AK47_BONUS)
        self.assertAlmostEqual(boosted - plain, mechanics.AK47_BONUS)
        self.assertLessEqual(
            mechanics.rob_chance(500, 0, 500, 0, False, bonus=1.0),
            mechanics.ROB_CHANCE_CEILING,
        )

    def test_bank_tax_is_one_percent(self):
        self.assertEqual(mechanics.BANK_TAX_RATE, 0.01)
        self.assertEqual(mechanics.bank_tax(10_000), 100)
        self.assertEqual(mechanics.bank_tax(500), 5)
        self.assertEqual(mechanics.bank_tax(99), 0)  # tiny deposits slip through
        self.assertEqual(mechanics.bank_tax(0), 0)

    def test_deposit_tax_stacks_on_the_running_balance(self):
        self.assertEqual(mechanics.deposit_tax(0, 99), 0)
        self.assertEqual(mechanics.deposit_tax(99, 99), 1)
        self.assertEqual(mechanics.deposit_tax(0, 198), 1)
        self.assertEqual(mechanics.deposit_tax(99, 1), 1)

        split = sum(mechanics.deposit_tax(balance, 99) for balance in (0, 99, 198))
        self.assertEqual(split, 2)
        self.assertEqual(split, mechanics.deposit_tax(0, 99 * 3))

    def test_selling_pays_a_cut_so_flipping_never_earns_anything(self):
        for item_id, meta in config.ITEMS.items():
            price = mechanics.sell_price(item_id)
            if meta["mythical"]:
                self.assertEqual(price, meta["price"])  # can't be bought, so no exploit
            else:
                self.assertEqual(price, int(meta["price"] * mechanics.SELL_RATE))
                self.assertLess(price, meta["price"])
                self.assertGreater(price, 0)
                self.assertLess(price - meta["price"], 0)  # buy then sell is always a loss

    def test_loaded_dice_rolls_are_stuck_in_the_winning_band(self):
        for _ in range(300):
            roll = mechanics.rigged_roll()
            self.assertGreater(roll, mechanics.GAMBLE_JACKPOT_THRESHOLD, roll)
            self.assertLessEqual(roll, mechanics.GAMBLE_WIN_THRESHOLD, roll)
        self.assertEqual(mechanics.sell_price("loaded_dice"), config.ITEMS["loaded_dice"]["price"])

    def test_bail_and_jail_helpers(self):
        self.assertEqual(mechanics.bail_cost(0), mechanics.BAIL_BASE)
        self.assertEqual(mechanics.bail_cost(1), mechanics.BAIL_BASE)
        self.assertEqual(mechanics.bail_cost(100), mechanics.BAIL_MAX)
        self.assertEqual(mechanics.unpaid_fine_jail(0), 0)
        self.assertEqual(mechanics.unpaid_fine_jail(100), 20)
        self.assertEqual(mechanics.next_jail_time(500, 100, ts=400), 600)
        self.assertEqual(mechanics.next_jail_time(900, 100, ts=400), 1000)

    def test_streak_logic(self):
        self.assertEqual(mechanics.streak_after(0, 0, 1000, ts=5000), 1)
        self.assertEqual(mechanics.streak_after(4500, 3, 1000, ts=5000), 4)
        self.assertEqual(mechanics.streak_after(1000, 3, 1000, ts=5000), 1)

    def test_cooldown_helpers(self):
        row = {"last_work": 1000, "jailed_until": 1500}
        self.assertEqual(mechanics.cooldown_remaining(row, "last_work", 100, ts=1050), 50)
        self.assertEqual(mechanics.cooldown_remaining(row, "last_work", 100, ts=1200), 0)
        self.assertTrue(mechanics.is_jailed(row, ts=1400))
        self.assertFalse(mechanics.is_jailed(row, ts=1600))
        self.assertEqual(mechanics.jail_remaining(row, ts=1400), 100)

    # ------------------------------------------------------------------ fish

    def test_fish_table_and_drops_are_well_formed(self):
        total = mechanics.FISH_MISS["chance"] + sum(
            catch["chance"] for catch in mechanics.FISH_CATCHES
        )
        self.assertAlmostEqual(total, 1.0)
        for catch in mechanics.FISH_CATCHES:
            self.assertGreaterEqual(catch["low"], 0)
            self.assertLess(catch["low"], catch["high"])
        for item_id, chance in mechanics.FISH_ITEM_DROPS:
            self.assertIn(item_id, config.ITEMS)
            self.assertGreater(chance, 0)
        self.assertAlmostEqual(
            sum(chance for _, chance in mechanics.FISH_ITEM_DROPS), 0.174
        )

    def test_fish_catches_land_in_their_ranges_and_can_miss(self):
        rng = random.Random(11)
        seen = set()
        misses = 0
        for _ in range(3000):
            catch = mechanics.fish_catch(rng)
            seen.add(catch["key"])
            if not catch["caught"]:
                misses += 1
                self.assertEqual(catch["coins"], 0)
                self.assertEqual(catch["tier"], "Miss")
            else:
                self.assertGreater(catch["coins"], 0)
        self.assertGreater(misses, 0)
        self.assertIn("boot", seen)
        self.assertIn("minnow", seen)

    def test_fish_bait_never_misses_and_trident_favours_rare_catches(self):
        rng = random.Random(12)
        for _ in range(1000):
            catch = mechanics.fish_catch(rng, bait=True)
            self.assertTrue(catch["caught"])
            self.assertNotEqual(catch["tier"], "Miss")

        rares = {"Rare", "Epic", "Legendary", "Mythical", "Secret"}

        def rare_ratio(trident: bool) -> float:
            rng = random.Random(13)
            catches = 4000
            rare = 0
            for _ in range(catches):
                catch = mechanics.fish_catch(rng, trident=trident)
                if catch["caught"] and catch["tier"] in rares:
                    rare += 1
            return rare / catches

        self.assertGreater(rare_ratio(True), rare_ratio(False))

    def test_fish_kraken_jackpot_and_gear_payout(self):
        catch = mechanics.fish_catch(jackpot=True)
        self.assertEqual(catch["name"], "Kraken")
        self.assertEqual(catch["tier"], "Secret")
        self.assertEqual(catch["coins"], mechanics.FISH_KRAKEN_JACKPOT)
        self.assertTrue(catch["caught"])

        self.assertEqual(mechanics.fish_payout(100), 100)
        self.assertEqual(mechanics.fish_payout(100, net=True), 125)
        self.assertEqual(mechanics.fish_payout(100, trident=True), 200)
        self.assertEqual(mechanics.fish_payout(100, net=True, trident=True), 225)

    def test_fish_item_drops_return_known_gear_or_nothing(self):
        rng = random.Random(14)
        seen = set()
        for _ in range(2000):
            drop = mechanics.fish_item_drop(rng)
            if drop is not None:
                self.assertIn(drop, config.ITEMS)
                seen.add(drop)
        self.assertIn("worm_bait", seen)

        class FixedRoll:
            def random(self) -> float:
                return 0.25

        self.assertIsNone(mechanics.fish_item_drop(FixedRoll()))
        self.assertEqual(mechanics.fish_item_drop(FixedRoll(), trident=True), "coffee")


class UtilsTests(unittest.TestCase):
    def test_parse_amount(self):
        self.assertEqual(utils.parse_amount("100", 500), 100)
        self.assertEqual(utils.parse_amount("1,500", 5000), 1500)
        self.assertEqual(utils.parse_amount("all", 420), 420)
        self.assertEqual(utils.parse_amount("half", 421), 210)
        self.assertEqual(utils.parse_amount("half", 1), 1)
        with self.assertRaises(ValueError):
            utils.parse_amount("all", 0)
        with self.assertRaises(ValueError):
            utils.parse_amount("lots", 500)
        with self.assertRaises(ValueError):
            utils.parse_amount("-5", 500)
        with self.assertRaises(ValueError):
            utils.parse_amount("501", 500)

    def test_humanize(self):
        self.assertEqual(utils.humanize(45), "45s")
        self.assertEqual(utils.humanize(90), "1m 30s")
        self.assertEqual(utils.humanize(3700), "1h 1m")
        self.assertEqual(utils.humanize(90000), "1d 1h")


class DatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        await self.db.connect()

    async def asyncTearDown(self):
        await self.db.close()
        self._tmp.cleanup()

    async def test_new_user_gets_starting_balance(self):
        row = await self.db.get_user(10)
        self.assertEqual(row["cash"], config.STARTING_CASH)
        self.assertEqual(row["bank"], 0)
        again = await self.db.get_user(10)
        self.assertEqual(again["cash"], config.STARTING_CASH)

    async def test_adjust_and_underflow(self):
        await self.db.adjust(10, cash=250)
        row = await self.db.get_user(10)
        self.assertEqual(row["cash"], config.STARTING_CASH + 250)
        with self.assertRaises(ValueError):
            await self.db.adjust(10, cash=-(config.STARTING_CASH + 251))
        row = await self.db.get_user(10)
        self.assertEqual(row["cash"], config.STARTING_CASH + 250)

    async def test_transfer(self):
        await self.db.transfer(10, 20, 100)
        self.assertEqual((await self.db.get_user(10))["cash"], config.STARTING_CASH - 100)
        self.assertEqual((await self.db.get_user(20))["cash"], config.STARTING_CASH + 100)
        with self.assertRaises(ValueError):
            await self.db.transfer(10, 20, 10_000_000)

    async def test_seed_users_creates_missing_wallets_only(self):
        await self.db.adjust(10, cash=100)
        self.assertEqual(await self.db.seed_users([10, 11, 12, 11]), [11, 12])
        self.assertEqual((await self.db.get_user(10))["cash"], config.STARTING_CASH + 100)
        self.assertEqual((await self.db.get_user(11))["cash"], config.STARTING_CASH)
        self.assertEqual(await self.db.seed_users([11, 12]), [])
        self.assertEqual(await self.db.seed_users([]), [])

    async def test_inventory(self):
        await self.db.add_item(10, "lockpick", 2)
        self.assertEqual(await self.db.get_item_qty(10, "lockpick"), 2)
        self.assertTrue(await self.db.remove_item(10, "lockpick", 1))
        self.assertFalse(await self.db.remove_item(10, "lockpick", 5))
        self.assertEqual(await self.db.get_item_qty(10, "lockpick"), 1)
        self.assertTrue(await self.db.remove_item(10, "lockpick", 1))
        self.assertEqual(await self.db.get_inventory(10), {})

    async def test_clear_inventory(self):
        await self.db.add_item(10, "lockpick", 2)
        await self.db.add_item(10, "vault", 1)
        self.assertEqual(await self.db.clear_inventory(10), 2)
        self.assertEqual(await self.db.get_inventory(10), {})
        self.assertEqual(await self.db.clear_inventory(10), 0)

    async def test_unarmed_users_get_nothing_from_fire_weapon(self):
        fired = await self.db.fire_weapon(99)
        self.assertEqual(fired["item_id"], "")
        self.assertEqual(fired["bonus"], 0.0)
        self.assertFalse(fired["broke"])
        self.assertFalse(fired["reloading"])
        self.assertEqual(await self.db.get_item_qty(99, "glock_18"), 0)

    async def test_glock_counts_shots_and_breaks_on_the_sixth(self):
        await self.db.add_item(10, "glock_18", 2)
        rng = _SequenceRng([0.99, 0.99, 0.10, 0.10])

        first = await self.db.fire_weapon(10, rng)
        self.assertEqual(first["item_id"], "glock_18")
        self.assertEqual(first["bonus"], mechanics.GLOCK_18_BONUS)
        self.assertFalse(first["broke"])
        self.assertEqual((await self.db.weapon_state(10, "glock_18"))["uses"], 1)

        await self.db.fire_weapon(10, rng)
        self.assertEqual((await self.db.weapon_state(10, "glock_18"))["uses"], 2)

        third = await self.db.fire_weapon(10, rng)  # 25% break, roll says boom
        self.assertTrue(third["broke"])
        self.assertEqual(await self.db.get_item_qty(10, "glock_18"), 1)  # spare takes over
        self.assertEqual((await self.db.weapon_state(10, "glock_18"))["uses"], 0)

        fourth = await self.db.fire_weapon(10, rng)  # fresh pistol, first shot never breaks
        self.assertFalse(fourth["broke"])
        self.assertEqual(await self.db.get_item_qty(10, "glock_18"), 1)
        self.assertEqual((await self.db.weapon_state(10, "glock_18"))["uses"], 1)

    async def test_ak47_drains_reloads_and_never_breaks(self):
        await self.db.add_item(10, "ak47", 1)
        self.assertEqual((await self.db.weapon_state(10, "ak47"))["ammo"], mechanics.AK47_AMMO)

        last = None
        for _ in range(mechanics.AK47_AMMO):
            last = await self.db.fire_weapon(10)
            self.assertFalse(last["broke"])
            self.assertFalse(last["reloading"])
            self.assertEqual(last["item_id"], "ak47")
        self.assertEqual(last["bonus"], mechanics.AK47_BONUS)

        state = await self.db.weapon_state(10, "ak47")
        self.assertEqual(state["ammo"], 0)
        self.assertGreater(state["reload_until"], mechanics.now_ts())

        reloading = await self.db.fire_weapon(10)
        self.assertTrue(reloading["reloading"])
        self.assertEqual(reloading["bonus"], 0.0)
        self.assertEqual(await self.db.get_item_qty(10, "ak47"), 1)

        await self.db._execute("UPDATE weapon_state SET reload_until = ?", (mechanics.now_ts() - 1,))
        ready = await self.db.fire_weapon(10)
        self.assertFalse(ready["reloading"])
        self.assertEqual(ready["bonus"], mechanics.AK47_BONUS)
        self.assertEqual((await self.db.weapon_state(10, "ak47"))["ammo"], mechanics.AK47_AMMO - 1)

    async def test_ak47_outranks_the_pistol(self):
        await self.db.add_item(10, "ak47", 1)
        await self.db.add_item(10, "glock_18", 1)

        fired = await self.db.fire_weapon(10)
        self.assertEqual(fired["item_id"], "ak47")
        self.assertEqual((await self.db.weapon_state(10, "glock_18"))["uses"], 0)

        await self.db._execute(
            "UPDATE weapon_state SET ammo = 0, reload_until = ?",
            (mechanics.now_ts() + 60,),
        )
        fallback = await self.db.fire_weapon(10)
        self.assertEqual(fallback["item_id"], "glock_18")
        self.assertEqual(fallback["bonus"], mechanics.GLOCK_18_BONUS)

    async def test_leaderboard_order(self):
        await self.db.adjust(10, cash=100)
        await self.db.adjust(20, cash=900, bank=100)
        await self.db.adjust(30, cash=500)
        board = await self.db.leaderboard()
        self.assertEqual([entry["user_id"] for entry in board], [20, 30, 10])
        start = config.STARTING_CASH
        self.assertEqual(board[0]["net"], start + 1000)
        self.assertEqual(board[1]["net"], start + 500)
        self.assertEqual(board[2]["net"], start + 100)

    async def test_expired_jail_costs_a_strike(self):
        await self.db.get_user(10)
        await self.db.update_user(10, jailed_until=1, jail_strikes=2)
        row = await self.db.get_user(10)
        self.assertEqual(row["jailed_until"], 0)
        self.assertEqual(row["jail_strikes"], 1)

    async def test_active_jail_is_kept(self):
        await self.db.get_user(10)
        await self.db.update_user(10, jailed_until=mechanics.now_ts() + 600, jail_strikes=2)
        row = await self.db.get_user(10)
        self.assertGreater(row["jailed_until"], mechanics.now_ts())
        self.assertEqual(row["jail_strikes"], 2)

    async def test_update_rejects_unknown_columns(self):
        with self.assertRaises(ValueError):
            await self.db.update_user(10, hackers=True)  # type: ignore[arg-type]

    async def test_settlement_flow(self):
        """End-to-end: crime fail -> jailed -> bail -> broke."""
        row = await self.db.get_user(10)
        outcome = {"jail": 600, "fine": 100}
        paid = min(row["cash"], outcome["fine"])
        await self.db.adjust(
            10,
            cash=-paid,
            jailed_until=mechanics.now_ts() + outcome["jail"],
            jail_strikes=row["jail_strikes"] + 1,
        )
        jailed = await self.db.get_user(10)
        self.assertTrue(mechanics.is_jailed(jailed))
        self.assertEqual(jailed["cash"], config.STARTING_CASH - paid)

        cost = mechanics.bail_cost(jailed["jail_strikes"])
        self.assertLessEqual(cost, jailed["cash"])
        await self.db.adjust(10, cash=-cost, jailed_until=0)
        free = await self.db.get_user(10)
        self.assertFalse(mechanics.is_jailed(free))
        self.assertEqual(free["cash"], config.STARTING_CASH - paid - cost)

    async def test_create_auction_escrows_the_items(self):
        await self.db.add_item(10, "lockpick", 2)
        with self.assertRaises(ValueError):
            await self.db.create_auction(10, 555, "vault", 1, 100, mechanics.now_ts() + 60)
        with self.assertRaises(ValueError):
            await self.db.create_auction(20, 555, "lockpick", 1, 100, mechanics.now_ts() + 60)

        auction = await self.db.create_auction(10, 555, "lockpick", 2, 100, mechanics.now_ts() + 60)
        self.assertEqual(await self.db.get_item_qty(10, "lockpick"), 0)
        self.assertEqual((auction["channel_id"], auction["current_bid"], auction["bidder_id"]), (555, 100, None))
        self.assertEqual([row["id"] for row in await self.db.active_auctions()], [auction["id"]])

    async def test_auction_bids_escrow_refund_and_settle(self):
        await self.db.add_item(10, "lockpick", 1)
        auction = await self.db.create_auction(10, 555, "lockpick", 1, 100, mechanics.now_ts() + 60)
        auction_id = auction["id"]

        with self.assertRaises(ValueError):
            await self.db.bid_auction(auction_id, 10, 200)  # your own auction
        with self.assertRaises(ValueError):
            await self.db.bid_auction(auction_id, 20, 99)  # under the starting bid
        with self.assertRaises(ValueError):
            await self.db.bid_auction(auction_id, 20, 5_000)  # more than the wallet holds
        with self.assertRaises(ValueError):
            await self.db.bid_auction(999, 20, 100)  # no such auction
        with self.assertRaises(ValueError):
            await self.db.cancel_auction(auction_id, 20)  # not yours

        await self.db.bid_auction(auction_id, 20, 100)
        self.assertEqual((await self.db.get_user(20))["cash"], config.STARTING_CASH - 100)
        with self.assertRaises(ValueError):
            await self.db.cancel_auction(auction_id, 10)  # a bid is already in

        await self.db.bid_auction(auction_id, 30, 150)
        self.assertEqual((await self.db.get_user(20))["cash"], config.STARTING_CASH)
        self.assertEqual((await self.db.get_user(30))["cash"], config.STARTING_CASH - 150)

        self.assertEqual(await self.db.due_auctions(mechanics.now_ts()), [])
        self.assertIsNone(await self.db.settle_auction(auction_id))

        await self.db._execute("UPDATE auctions SET ends_at = ?", (mechanics.now_ts() - 1,))
        settled = await self.db.settle_auction(auction_id)
        self.assertEqual(settled["bidder_id"], 30)
        self.assertEqual(await self.db.get_item_qty(30, "lockpick"), 1)
        self.assertEqual(await self.db.get_item_qty(10, "lockpick"), 0)
        self.assertEqual((await self.db.get_user(10))["cash"], config.STARTING_CASH + 150)
        self.assertIsNone(await self.db.get_auction(auction_id))
        self.assertIsNone(await self.db.settle_auction(auction_id))

    async def test_auction_with_nobody_bidding_goes_back_to_the_seller(self):
        await self.db.add_item(10, "vault", 1)
        auction = await self.db.create_auction(10, 555, "vault", 1, 100, mechanics.now_ts() + 60)
        await self.db.cancel_auction(auction["id"], 10)
        self.assertEqual(await self.db.get_item_qty(10, "vault"), 1)
        self.assertIsNone(await self.db.get_auction(auction["id"]))

        auction = await self.db.create_auction(10, 555, "vault", 1, 100, mechanics.now_ts() - 1)
        await self.db._execute("UPDATE auctions SET ends_at = ?", (mechanics.now_ts() - 1,))
        settled = await self.db.settle_auction(auction["id"])
        self.assertIsNone(settled["bidder_id"])
        self.assertEqual(await self.db.get_item_qty(10, "vault"), 1)
        self.assertEqual((await self.db.get_user(10))["cash"], config.STARTING_CASH)

    # ------------------------------------------------------------- giveaways

    async def test_giveaway_escrows_the_prize(self):
        soon = mechanics.now_ts() + 60
        with self.assertRaises(ValueError):
            await self.db.create_giveaway(10, 555, "coins", amount=10_000, ends_at=soon)
        with self.assertRaises(ValueError):
            await self.db.create_giveaway(10, 555, "item", item_id="lockpick", qty=1, ends_at=soon)
        with self.assertRaises(ValueError):
            await self.db.create_giveaway(10, 555, "potato", ends_at=soon)

        giveaway = await self.db.create_giveaway(10, 555, "coins", amount=200, ends_at=soon)
        self.assertEqual((await self.db.get_user(10))["cash"], config.STARTING_CASH - 200)
        self.assertEqual([row["id"] for row in await self.db.open_giveaways()], [giveaway["id"]])
        self.assertEqual(await self.db.due_giveaways(mechanics.now_ts()), [])

        await self.db.add_item(10, "lockpick", 2)
        items = await self.db.create_giveaway(10, 555, "item", item_id="lockpick", qty=2, winners=2, ends_at=soon)
        self.assertEqual(await self.db.get_item_qty(10, "lockpick"), 0)
        self.assertEqual(items["winners"], 2)

        custom = await self.db.create_giveaway(10, 555, "custom", prize_text="1 air particle", ends_at=soon)
        row = await self.db.get_giveaway(custom["id"])
        self.assertEqual(row["prize_text"], "1 air particle")
        self.assertEqual((await self.db.get_user(10))["cash"], config.STARTING_CASH - 200)

    async def test_giveaway_entries_and_draw(self):
        giveaway = await self.db.create_giveaway(
            10, 555, "coins", amount=100, winners=2, ends_at=mechanics.now_ts() + 60
        )
        self.assertEqual(await self.db.enter_giveaway(giveaway["id"], 20), 1)
        self.assertEqual(await self.db.enter_giveaway(giveaway["id"], 30), 2)
        with self.assertRaises(ValueError):
            await self.db.enter_giveaway(giveaway["id"], 20)
        with self.assertRaises(ValueError):
            await self.db.enter_giveaway(999, 30)
        self.assertEqual(await self.db.giveaway_entries(giveaway["id"]), [20, 30])
        self.assertIsNone(await self.db.giveaway_by_message(999_999))

        await self.db.set_giveaway_message(giveaway["id"], 4242)
        self.assertEqual((await self.db.giveaway_by_message(4242))["id"], giveaway["id"])

        await self.db._execute("UPDATE giveaways SET ends_at = ?", (mechanics.now_ts() - 1,))
        self.assertEqual(
            [row["id"] for row in await self.db.due_giveaways(mechanics.now_ts())], [giveaway["id"]]
        )
        with self.assertRaises(ValueError):
            await self.db.enter_giveaway(giveaway["id"], 40)

        drawn = await self.db.draw_giveaway(giveaway["id"], [20, 30])
        self.assertEqual(drawn["status"], "drawn")
        self.assertEqual((await self.db.get_user(20))["cash"], config.STARTING_CASH + 50)
        self.assertEqual((await self.db.get_user(30))["cash"], config.STARTING_CASH + 50)
        self.assertEqual(await self.db.giveaway_entries(giveaway["id"]), [])
        self.assertEqual(await self.db.open_giveaways(), [])
        self.assertIsNone(await self.db.draw_giveaway(giveaway["id"], [20]))
        self.assertIsNone(await self.db.giveaway_by_message(4242))

    async def test_giveaway_split_keeps_the_remainder_with_the_host(self):
        giveaway = await self.db.create_giveaway(
            10, 555, "coins", amount=105, winners=3, ends_at=mechanics.now_ts() - 1
        )
        drawn = await self.db.draw_giveaway(giveaway["id"], [20, 30])
        self.assertEqual(drawn["status"], "drawn")
        self.assertEqual((await self.db.get_user(20))["cash"], config.STARTING_CASH + 52)
        self.assertEqual((await self.db.get_user(30))["cash"], config.STARTING_CASH + 52)
        self.assertEqual((await self.db.get_user(10))["cash"], config.STARTING_CASH - 105 + 1)

    async def test_giveaway_with_nobody_entering_returns_the_prize(self):
        giveaway = await self.db.create_giveaway(
            10, 555, "coins", amount=300, ends_at=mechanics.now_ts() - 1
        )
        drawn = await self.db.draw_giveaway(giveaway["id"], [])
        self.assertEqual(drawn["status"], "drawn")
        self.assertEqual((await self.db.get_user(10))["cash"], config.STARTING_CASH)

    async def test_giveaway_cancel_only_works_for_the_host(self):
        await self.db.add_item(10, "vault", 1)
        giveaway = await self.db.create_giveaway(
            10, 555, "item", item_id="vault", qty=1, ends_at=mechanics.now_ts() + 60
        )
        await self.db.enter_giveaway(giveaway["id"], 20)
        with self.assertRaises(ValueError):
            await self.db.cancel_giveaway(giveaway["id"], 20)
        with self.assertRaises(ValueError):
            await self.db.cancel_giveaway(999, 10)

        await self.db.cancel_giveaway(giveaway["id"], 10)
        self.assertEqual(await self.db.get_item_qty(10, "vault"), 1)
        self.assertIsNone(await self.db.get_giveaway(giveaway["id"]))
        self.assertEqual(await self.db.giveaway_entries(giveaway["id"]), [])
        with self.assertRaises(ValueError):
            await self.db.cancel_giveaway(giveaway["id"], 10)


class LegacyMigrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_per_server_rows_are_merged_into_one_wallet(self):
        tmp = tempfile.TemporaryDirectory()
        path = str(Path(tmp.name) / "legacy.db")
        conn = sqlite3.connect(path)
        conn.executescript(
            """
            CREATE TABLE users (
                user_id      INTEGER NOT NULL,
                guild_id     INTEGER NOT NULL,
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
                PRIMARY KEY (user_id, guild_id)
            );
            CREATE TABLE inventory (
                user_id  INTEGER NOT NULL,
                guild_id INTEGER NOT NULL,
                item_id  TEXT    NOT NULL,
                qty      INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, guild_id, item_id)
            );
            INSERT INTO users (user_id, guild_id, cash, bank, jail_strikes) VALUES
                (1, 100, 700, 300, 1),
                (1, 200, 500, 0, 2),
                (2, 100, 500, 0, 0);
            INSERT INTO inventory (user_id, guild_id, item_id, qty) VALUES
                (1, 100, 'lockpick', 1),
                (1, 200, 'lockpick', 2),
                (2, 100, 'vault', 1);
            """
        )
        conn.commit()
        conn.close()

        db = Database(path)
        await db.connect()
        try:
            self.assertTrue(Path(f"{path}.bak").exists())
            row = await db.get_user(1)
            self.assertEqual((row["cash"], row["bank"]), (1200, 300))
            self.assertEqual(row["jail_strikes"], 2)
            self.assertEqual(await db.get_item_qty(1, "lockpick"), 3)
            self.assertEqual(await db.get_item_qty(2, "vault"), 1)
            board = await db.leaderboard()
            self.assertEqual([entry["user_id"] for entry in board], [1, 2])
        finally:
            await db.close()

        again = Database(path)
        await again.connect()
        try:
            self.assertEqual((await again.get_user(1))["cash"], 1200)
        finally:
            await again.close()
            tmp.cleanup()

    async def test_a_table_written_before_the_rigged_column_gets_it_on_connect(self):
        tmp = tempfile.TemporaryDirectory()
        path = str(Path(tmp.name) / "old.db")
        conn = sqlite3.connect(path)
        conn.executescript(
            """
            CREATE TABLE users (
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
            INSERT INTO users (user_id, cash) VALUES (1, 500);
            """
        )
        conn.commit()
        conn.close()

        db = Database(path)
        await db.connect()
        try:
            row = await db.get_user(1)
            self.assertEqual(row["rigged_gamble"], 0)
            await db.update_user(1, rigged_gamble=1)
            self.assertEqual((await db.get_user(1))["rigged_gamble"], 1)
            await db.adjust(1, cash=-10, rigged_gamble=0)
            self.assertEqual((await db.get_user(1))["rigged_gamble"], 0)
            self.assertEqual(
                (row["last_fish"], row["bait_charges"], row["fish_jackpot"]), (0, 0, 0)
            )
            await db.update_user(1, last_fish=123, bait_charges=2, fish_jackpot=1)
            row = await db.get_user(1)
            self.assertEqual(
                (row["last_fish"], row["bait_charges"], row["fish_jackpot"]), (123, 2, 1)
            )
        finally:
            await db.close()
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
