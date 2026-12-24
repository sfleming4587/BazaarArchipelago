import asyncio
import os
import tempfile
import unittest
from unittest import mock

from NetUtils import NetworkItem, NetworkSlot, SlotType

from ..client import BazaarContext, catch_up, dispatch
from ..data import CARDS
from ..items import BASE_ID, EVENT_RARITY_ID, GAME, SLOT_DATA_VERSION, item_name_to_id
from ..locations import day_location, location_name_to_id, monster_location, pvp_location, win_location
from ..logparser import (CardGained, CardSold, CardTransformed, DayReached, HeroSelected, LogParser, MonsterFought,
                         PvPFought, RunEnded, RunStarted)

LOCKED = next(c for c in CARDS if c.shop and c.hero == "Vanessa")
BRONZE_MONSTER = "bb1e3506-3735-4669-be90-915a55a7ee05"  # Fanged Inglet
# cards by their game guid (never by name: owner 2026-11-13/16)
SCRAP, MYRRH = "6ba3778c-e760-44f3-b3b4-a4b4ca267cc2", "01f6e150-ba23-429c-a43b-2508f63fc798"
TEMPORARY_SHELTER = "40c54925-3b1b-475d-9d68-6b668fd023fe"
SHIPMENT = "103cd65b-0b3d-418d-92d8-0dfa5f19d7c4"
MITTELS_PACKAGE = "029ed0ac-823c-42f9-ad2c-d851182629af"  # Mittel's Package (one of three), hidden tag Package
VENDING_MACHINE, SODA_MACHINE = "7827d946-0204-4897-b3e4-bd7cec8e3979", "16005305-bce3-4cae-8c90-8b6560def112"
MYSTERY_FLAVOR = "78eb19fd-4da4-45d5-b4cb-d669b50b6ed6"


class ClientTestBase(unittest.TestCase):
    heroes_owned = ("Vanessa",)

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        patcher = mock.patch("Utils.user_path", lambda *parts: os.path.join(self.tmp.name, *parts))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(BazaarContext.flush_state)  # runs first: no save lands in a deleted folder
        self.loop = asyncio.new_event_loop()  # CommonContext starts background tasks, so it needs a running loop
        self.addCleanup(self.close_loop)

        async def make() -> BazaarContext:
            return BazaarContext()
        self.ctx = self.loop.run_until_complete(make())
        self.ctx.caught_up = True  # as after watch_log's catch-up: tests feed events straight in
        # a complete slot_data, as the world sends it (the client has no defaults for missing keys any more)
        self.ctx.slot_data = {"heroes": ["Vanessa", "Dooley"], "starting_hero": "Vanessa", "max_day": 15,
                              "heroes_required": 2, "pvp_win_checks": True, "lock_items": [BASE_ID + LOCKED.ap_id],
                              "monster_tiers": {str(d): ["Bronze", "Silver"] for d in range(1, 16)},
                              "expedition_ticket_unlocks": "progressive", "sizeinator_unlock": "with_tiny_world_ticket",
                              "death_link": False, "death_link_amnesty": 0, "death_links_before_concede": 1,
                              "death_links_same_run": False, "sell_trap_days": 2, "death_link_on_concede": False,
                              "logic": {"day_10": 0, "last_day": 0, "diamond": 0, "legendary": 0}, "power_items": 0,
                              "encounter_locks": [], "event_rarity": 0, "exempt_expeditions": True,
                              "created_items": 0, "slot_data_version": SLOT_DATA_VERSION}
        self.ctx.items_received = [NetworkItem(item_name_to_id[f"Hero: {h}"], 0, 0, 0) for h in self.heroes_owned]
        self.sent: set = set()

        async def fake_check(ids):
            self.sent |= set(ids)
            return set(ids)
        self.ctx.check_locations = fake_check
        self.ctx.send_msgs = mock.AsyncMock()
        self.parser = LogParser()

    def close_loop(self) -> None:
        for task in asyncio.all_tasks(self.loop):
            task.cancel()
        self.loop.run_until_complete(asyncio.sleep(0))
        self.loop.close()

    def await_(self, coroutine):
        return self.loop.run_until_complete(coroutine)

    def play(self, *events) -> None:
        async def run():
            for event in events:
                await dispatch(self.ctx, event)
        self.await_(run())

    def was_sent(self, name: str) -> bool:
        return location_name_to_id[name] in self.sent

    def see_board(self, *instances: str) -> None:
        """Memory reads your board (a shop screen): the given instances, or by default all the log says you hold."""
        from ..memreader import Snapshot
        held = self.ctx.run.get("inventory", {})
        board = tuple((n, held.get(i, LOCKED.guid), i) for n, i in enumerate(instances or tuple(held)))
        self.ctx.read_board(Snapshot("Encounter", None, (), level=1, board=board))


class TestBlocking(ClientTestBase):
    def test_holding_a_locked_card_blocks_checks_until_sold(self) -> None:
        self.play(RunStarted("Vanessa"), DayReached(1), CardGained(LOCKED.guid, "itm_x", False), DayReached(2),
                  MonsterFought(BRONZE_MONSTER, 2, True))
        self.assertTrue(self.was_sent(day_location("Vanessa", 1)))
        self.assertFalse(self.was_sent(day_location("Vanessa", 2)))
        self.assertFalse(self.was_sent(monster_location("Vanessa", 2, "Bronze")))
        self.assertIn("UNTIL", self.ctx.blocked_reason())

        self.play(CardSold("itm_x"), DayReached(3))
        self.assertIsNone(self.ctx.blocked_reason())
        self.assertTrue(self.was_sent(day_location("Vanessa", 3)))

    def test_victory_while_holding_sends_nothing(self) -> None:
        self.play(RunStarted("Vanessa"), CardGained(LOCKED.guid, "itm_x", False), PvPFought(10, True),
                  RunEnded(True, 10))
        self.assertFalse(self.was_sent(win_location("Vanessa")))

    def test_unlock_arriving_from_the_server_while_holding_unblocks(self) -> None:
        """User, 2026-10-05: receiving the unlock for a locked card you hold removes the check blocker - through the
        real server message, and checks count again from then on."""
        from CommonClient import process_server_cmd
        self.play(RunStarted("Vanessa"), CardGained(LOCKED.guid, "itm_x", False), DayReached(1))
        self.assertIn("UNTIL", self.ctx.blocked_reason())
        self.assertFalse(self.was_sent(day_location("Vanessa", 1)))
        index = len(self.ctx.items_received)
        self.await_(process_server_cmd(self.ctx, {"cmd": "ReceivedItems", "index": index,
                                                  "items": [NetworkItem(BASE_ID + LOCKED.ap_id, 0, 0, 0)]}))
        self.assertIsNone(self.ctx.blocked_reason())
        self.assertEqual(self.ctx.run["held"], {})
        self.play(DayReached(2))
        self.assertTrue(self.was_sent(day_location("Vanessa", 2)))

    def test_unlock_while_holding_unblocks(self) -> None:
        self.play(RunStarted("Vanessa"), CardGained(LOCKED.guid, "itm_x", False))
        self.ctx.items_received.append(NetworkItem(BASE_ID + LOCKED.ap_id, 0, 0, 0))
        self.ctx.refresh_held()
        self.assertIsNone(self.ctx.blocked_reason())


class TestDeathLink(ClientTestBase):
    def test_received_deathlink_shuts_off_checks_including_the_current_fight(self) -> None:
        self.play(RunStarted("Vanessa"), DayReached(1))
        self.ctx.on_deathlink({"time": 1.0, "source": "Friend", "cause": "Friend fell."})
        self.play(MonsterFought(BRONZE_MONSTER, 1, True), PvPFought(1, True), DayReached(2), RunEnded(True, 2))
        self.assertEqual(self.sent, {location_name_to_id[day_location("Vanessa", 1)]})

    def test_next_run_counts_again(self) -> None:
        self.play(RunStarted("Vanessa"))
        self.ctx.on_deathlink({"time": 1.0, "source": "Friend", "cause": "Friend fell."})
        self.play(RunEnded(False, 1), RunStarted("Vanessa"), DayReached(1))
        self.assertTrue(self.was_sent(day_location("Vanessa", 1)))


class TestDeathLinksBeforeConcede(ClientTestBase):
    """User, 2026-10-05: N DeathLinks received before a forced concede, not necessarily in the same run; DeathLinks
    that arrive outside a run (dodges) don't count."""

    def setUp(self) -> None:
        super().setUp()
        self.ctx.slot_data["death_links_before_concede"] = 2

    def die(self) -> None:
        self.ctx.on_deathlink({"time": 1.0, "source": "Friend", "cause": "Friend fell."})

    def test_the_second_one_forces_a_concede_even_in_a_later_run(self) -> None:
        self.ctx.slot_data["death_links_same_run"] = False
        self.play(RunStarted("Vanessa"))
        self.die()
        self.assertIsNone(self.ctx.blocked_reason())  # survived: checks still count
        self.play(DayReached(1), RunEnded(False, 1, conceded=True), RunStarted("Vanessa"))
        self.die()
        self.assertIn("DEATHLINK", self.ctx.blocked_reason())

    def test_dodges_dont_count_and_the_count_starts_over(self) -> None:
        self.ctx.slot_data["death_links_same_run"] = False
        self.die()  # not in a run: a dodge
        self.play(RunStarted("Vanessa"))
        self.die()
        self.assertIsNone(self.ctx.blocked_reason())
        self.die()
        self.assertIn("DEATHLINK", self.ctx.blocked_reason())
        self.die()  # already conceding: doesn't count toward the next one
        self.play(RunEnded(False, 1, conceded=True), RunStarted("Vanessa"))
        self.die()
        self.assertIsNone(self.ctx.blocked_reason())

    def test_same_run_starts_the_count_over_each_run(self) -> None:
        self.ctx.slot_data["death_links_same_run"] = True
        self.play(RunStarted("Vanessa"))
        self.die()
        self.play(RunEnded(False, 1, conceded=True), RunStarted("Vanessa"))
        self.die()
        self.assertIsNone(self.ctx.blocked_reason())  # 1/2 in this run
        self.die()
        self.assertIn("DEATHLINK", self.ctx.blocked_reason())

    def test_the_count_survives_a_client_restart(self) -> None:
        self.play(RunStarted("Vanessa"))
        self.die()
        self.ctx.deathlinks_received = 0
        self.ctx.load_state()
        self.assertEqual(self.ctx.deathlinks_received, 1)


class TestTenWins(ClientTestBase):
    def test_ten_wins_sends_every_check_of_that_hero(self) -> None:
        """A friend's report (2026-10-05): monsters missed on days the run did play stayed unsent. Owner: a 10-win
        run sends every check that hero has."""
        from ..locations import hero_checks
        self.play(RunStarted("Vanessa"), DayReached(1), DayReached(4), MonsterFought(BRONZE_MONSTER, 4, False),
                  PvPFought(4, True), RunEnded(True, 10))
        everything = {location_name_to_id[c.name] for c in hero_checks("Vanessa", 15, True, self.ctx.tiers)}
        self.assertEqual(self.sent, everything)
        self.assertTrue(self.was_sent(monster_location("Vanessa", 4, "Bronze")))


class TestCollectedChecks(ClientTestBase):
    """Owner, 2026-10-15: skel's goal collected Jules/Stelle/Mak - 10 Wins (and 225 more) out of Sulldog's world;
    Sulldog's client then declared the goal, and its tracker would show checks done for a hero never played. Only
    checks your own client sent count, from any computer; the goal is also checked on connect."""
    heroes_owned = ("Vanessa", "Dooley")

    def sent_record(self) -> set:
        return set(self.ctx.stored_data.get(self.ctx.sent_key()) or ())

    def store(self, ids) -> None:
        """What the server's Set reply does: CommonClient writes stored_data, then calls on_package."""
        self.ctx.stored_data[self.ctx.sent_key()] = sorted(ids)
        self.play()  # inside the loop: check_goal starts a task
        self.loop.run_until_complete(self._reply("SetReply", {"key": self.ctx.sent_key(), "value": sorted(ids)}))

    async def _reply(self, cmd, args) -> None:
        self.ctx.on_package(cmd, args)

    def test_checks_collected_by_another_player_show_done_but_never_win(self) -> None:
        """Like Hollow Knight's client: collected checks show as done; the goal is the player's own."""
        collected = {location_name_to_id[win_location(h)] for h in ("Vanessa", "Dooley")} \
            | {location_name_to_id[day_location("Dooley", d)] for d in range(1, 8)}
        self.ctx.checked_locations = set(collected)
        self.assertEqual(self.ctx.done() & collected, collected)
        self.assertEqual(self.ctx.heroes_won(), [])
        self.play(RunStarted("Vanessa"), DayReached(1))  # the next check sent is what fired the goal before
        self.assertFalse(self.ctx.goal_sent)

    def test_every_check_you_send_is_stored_on_the_server(self) -> None:
        self.play(RunStarted("Vanessa"), DayReached(1))
        sets = [m for call in self.ctx.send_msgs.call_args_list for m in call.args[0] if m["cmd"] == "Set"]
        self.assertEqual([(m["key"], m["operations"]) for m in sets],
                         [(self.ctx.sent_key(), [{"operation": "update",
                                                   "value": [location_name_to_id[day_location("Vanessa", 1)]]}])])

    def test_your_own_10_win_runs_reach_the_goal(self) -> None:
        self.play(RunStarted("Vanessa"), DayReached(1), RunEnded(True, 10))
        self.assertEqual((self.ctx.heroes_won(), self.ctx.goal_sent), (["Vanessa"], False))
        self.play(RunStarted("Dooley"), DayReached(1), RunEnded(True, 10))
        self.assertTrue(self.ctx.goal_sent)

    def test_wins_sent_from_another_computer_reach_the_goal_on_connect(self) -> None:
        self.store({location_name_to_id[win_location(h)] for h in ("Vanessa", "Dooley")})
        self.assertTrue(self.ctx.goal_sent)

    def test_checks_sent_while_offline_are_stored_on_reconnect(self) -> None:
        self.ctx.locations_checked = {location_name_to_id[day_location("Vanessa", 1)]}
        self.ctx.set_notify = mock.Mock()
        self.loop.run_until_complete(self._reply("Connected", {"slot_data": self.ctx.slot_data}))
        self.play()  # let the started task run
        sets = [m for call in self.ctx.send_msgs.call_args_list for m in call.args[0] if m["cmd"] == "Set"]
        self.assertEqual([m["operations"][0]["value"] for m in sets], [[location_name_to_id[day_location("Vanessa", 1)]]])
        self.ctx.set_notify.assert_called_once_with(self.ctx.sent_key())

    def test_a_blocked_10_win_run_sends_and_stores_nothing(self) -> None:
        self.ctx.items_received = self.ctx.items_received[:1]  # Dooley locked
        self.play(RunStarted("Dooley"), DayReached(1), RunEnded(True, 10))
        self.assertEqual((self.ctx.heroes_won(), self.ctx.done()), ([], set()))


class TestLockedHero(ClientTestBase):
    def test_locked_hero_blocks_everything(self) -> None:
        self.play(RunStarted("Dooley"), DayReached(1), MonsterFought(BRONZE_MONSTER, 1, True), PvPFought(1, True),
                  RunEnded(True, 1))
        self.assertEqual(self.sent, set())
        self.assertIn("DOOLEY IS LOCKED", self.ctx.blocked_reason() or "DOOLEY IS LOCKED")


class TestPvPWins(ClientTestBase):
    """A mid-run PvP win is counted from the "Waiting for N exit tasks" line (no question any more)."""

    def test_win_signal_sends_the_check(self) -> None:
        self.play(RunStarted("Vanessa"), PvPFought(1, True))
        self.assertTrue(self.was_sent("Vanessa - Day 1 PvP Win"))

    def test_no_signal_is_a_loss(self) -> None:
        self.play(RunStarted("Vanessa"), PvPFought(1, False))
        self.assertFalse(self.was_sent("Vanessa - Day 1 PvP Win"))

    def test_win_while_holding_a_locked_card_is_not_sent(self) -> None:
        self.play(RunStarted("Vanessa"), CardGained(LOCKED.guid, "itm_x", False), PvPFought(1, True))
        self.assertFalse(self.was_sent("Vanessa - Day 1 PvP Win"))


class TestCatchUp(ClientTestBase):
    def setUp(self) -> None:
        super().setUp()
        # the client followed this seed before (on a first connection an open run never counts: TestMissedRuns)
        self.ctx.watched = {"log": self.ctx.log_session, "runs": 0}
        self.ctx.position = {"log": self.ctx.log_session, "events": 0}

    def test_catch_up_keeps_log_order(self) -> None:
        """Starting the client mid-run must block the same checks live play would have blocked."""
        past = [RunStarted("Vanessa"), DayReached(1), CardGained(LOCKED.guid, "itm_x", False), DayReached(2)]
        self.parser.in_run, self.parser.hero, self.parser.day = True, "Vanessa", 2
        self.await_(catch_up(self.ctx, self.parser, past))
        self.assertTrue(self.was_sent(day_location("Vanessa", 1)))
        self.assertFalse(self.was_sent(day_location("Vanessa", 2)))

    def test_run_outside_logic_at_start_needs_a_concede(self) -> None:
        """A run already holding a locked card when the client starts can't be fixed by selling, only conceded,
        and conceding it sends no DeathLink."""
        self.ctx.tags = self.ctx.tags | {"DeathLink"}
        self.ctx.slot_data["death_link_on_concede"] = True
        self.ctx.send_death = mock.AsyncMock()
        past = [RunStarted("Vanessa"), CardGained(LOCKED.guid, "itm_x", False)]
        self.parser.in_run, self.parser.hero, self.parser.day = True, "Vanessa", 1
        self.await_(catch_up(self.ctx, self.parser, past))
        self.play(CardSold("itm_x"), DayReached(2))
        self.assertIn("CONCEDE", self.ctx.blocked_reason())
        self.assertFalse(self.was_sent(day_location("Vanessa", 2)))
        self.play(RunEnded(False, 2, conceded=True), RunStarted("Vanessa"), DayReached(1))
        self.ctx.send_death.assert_not_called()
        self.assertTrue(self.was_sent(day_location("Vanessa", 1)))

    def test_clean_run_at_start_keeps_counting(self) -> None:
        past = [RunStarted("Vanessa"), DayReached(1)]
        self.parser.in_run, self.parser.hero, self.parser.day = True, "Vanessa", 1
        self.await_(catch_up(self.ctx, self.parser, past))
        self.assertIsNone(self.ctx.blocked_reason())


class TestRunHeroFromMemory(ClientTestBase):
    """2026-12-23, patch 1.0.13638: the log no longer names the hero, so every run started as "Unknown" and counted
    nothing. The hero of the run going on now comes from memory (Reader.run_hero)."""

    def setUp(self) -> None:
        super().setUp()
        self.ctx.watched = {"log": self.ctx.log_session, "runs": 0}  # followed before (as TestCatchUp)
        self.ctx.position = {"log": self.ctx.log_session, "events": 0}
        self.ctx.reader = mock.Mock()
        self.ctx.reader.run_hero.return_value = "Vanessa"
        self.ctx.reader.run_mode.return_value = None

    def test_a_run_going_on_counts_with_memory_s_hero(self) -> None:
        past = [RunStarted("Unknown"), DayReached(1)]
        self.parser.in_run, self.parser.day = True, 1
        self.await_(catch_up(self.ctx, self.parser, past))
        self.assertEqual(self.ctx.run["hero"], "Vanessa")
        self.assertTrue(self.was_sent(day_location("Vanessa", 1)))

    def test_the_game_s_code_becomes_the_hero(self) -> None:
        self.ctx.reader.run_hero.return_value = "Hero8"
        self.assertEqual(self.ctx.with_run_facts(RunStarted("Unknown", 3)), RunStarted("The Dragons", 3))

    def test_memory_that_cannot_tell_keeps_the_log_s_hero(self) -> None:
        self.ctx.reader.run_hero.return_value = None
        self.assertEqual(self.ctx.with_run_facts(RunStarted("Unknown")), RunStarted("Unknown"))
        self.ctx.reader = None  # no reader at all (not on Windows)
        self.assertEqual(self.ctx.with_run_facts(RunStarted("Unknown")), RunStarted("Unknown"))

    def test_a_run_that_is_over_never_takes_memory_s_hero(self) -> None:
        """Memory holds only the run going on now (or the last one, kept): a run that ended is never given it."""
        past = [RunStarted("Unknown"), DayReached(1), RunEnded(False, 1)]
        self.await_(catch_up(self.ctx, self.parser, past))
        self.ctx.reader.run_hero.assert_not_called()


class TestLateRunHero(ClientTestBase):
    """Review 2026-12-23: a run that started while memory couldn't tell its hero stayed "Unknown" - every check
    blocked - for the whole run. Memory naming it later makes it count from then on."""

    def test_an_unknown_run_counts_once_memory_names_its_hero(self) -> None:
        self.play(RunStarted("Unknown"), DayReached(1))
        self.assertFalse(self.was_sent(day_location("Vanessa", 1)))  # nobody knew whose day it was
        self.ctx.adopt_run_hero("Vanessa")
        self.play(DayReached(2))
        self.assertEqual(self.ctx.run["hero"], "Vanessa")
        self.assertTrue(self.was_sent(day_location("Vanessa", 2)))

    def test_a_late_locked_hero_is_blocked_like_at_the_start(self) -> None:
        self.play(RunStarted("Unknown"))
        self.ctx.adopt_run_hero("Dooley")  # in the seed, not unlocked
        self.play(DayReached(2))
        self.assertEqual(self.sent, set())
        self.assertFalse(self.ctx.run["legal"])

    def test_a_known_hero_is_never_replaced(self) -> None:
        self.play(RunStarted("Vanessa"))
        self.ctx.adopt_run_hero("Dooley")
        self.assertEqual(self.ctx.run["hero"], "Vanessa")


class TestTournamentRuns(ClientTestBase):
    """Owner, 2026-12-23: "Ranked is fine, it plays the same as the unranked version, NO TOURNAMENTS". A Tournament
    run is outside Archipelago: no checks, no blocks, no DeathLink - like no run at all."""

    def test_a_tournament_run_counts_nothing_and_sends_no_deathlink(self) -> None:
        self.ctx.tags = self.ctx.tags | {"DeathLink"}
        self.ctx.slot_data.update(death_link=True, death_link_on_concede=True)
        self.ctx.send_death = mock.AsyncMock()
        self.play(RunStarted("Vanessa", 0, "Tournament"), DayReached(1), CardGained(LOCKED.guid, "itm_x", False),
                  PvPFought(1, True), DayReached(2), RunEnded(False, 2, conceded=True))
        self.assertEqual(self.sent, set())
        self.assertIsNone(self.ctx.blocked_reason())
        self.ctx.send_death.assert_not_called()

    def test_the_next_normal_run_counts_again(self) -> None:
        self.play(RunStarted("Vanessa", 0, "Tournament"), RunEnded(False, 1), RunStarted("Vanessa", 1, "Unranked"),
                  DayReached(1))
        self.assertTrue(self.was_sent(day_location("Vanessa", 1)))

    def test_ranked_counts_like_unranked(self) -> None:
        self.play(RunStarted("Vanessa", 0, "Ranked"), DayReached(1))
        self.assertTrue(self.was_sent(day_location("Vanessa", 1)))

    def test_no_menu_text_over_a_tournament_board(self) -> None:
        """Review 2026-12-23: a Tournament run isn't an active run, but its board is up - no menu hero panel text."""
        self.play(RunStarted("Vanessa", 0, "Tournament"))
        self.ctx.handle_board_open(True)
        self.ctx.handle_menu_hero("Dooley")  # a stale menu display read during the run
        text, warning, big = self.ctx.status_line()
        self.assertFalse(big)
        self.assertNotIn("IS LOCKED", text or "")

    def test_memory_s_mode_reaches_the_run_start(self) -> None:
        self.ctx.reader = mock.Mock()
        self.ctx.reader.run_hero.return_value, self.ctx.reader.run_mode.return_value = "Mak", "Tournament"
        self.assertEqual(self.ctx.with_run_facts(RunStarted("Unknown")), RunStarted("Mak", 0, "Tournament"))


class TestSavedState(ClientTestBase):
    def test_a_new_seed_does_not_inherit_the_old_seeds_run(self) -> None:
        """The free-Dragons-check bug: saved state was keyed on seed_name, which CommonClient never sets."""
        self.ctx.slot = 1
        self.ctx.on_package("RoomInfo", {"seed_name": "old"})
        self.play(RunStarted("Vanessa"))
        self.ctx.save_state()
        self.ctx.on_package("RoomInfo", {"seed_name": "new"})
        self.ctx.load_state()
        self.assertEqual(self.ctx.run, {})


class TestStatusLine(ClientTestBase):
    def setUp(self) -> None:
        super().setUp()
        from ..memreader import Snapshot
        self.ctx.memory = Snapshot(None, None, ())  # the reader is on, at the menu

    def test_menu_panel_hides_while_the_reader_is_off_and_on_a_runs_end_screen(self) -> None:
        """Owner, 2026-10-02: it stayed up over character select and settings with the reader off, and showed on
        the win/lose screen."""
        from ..memreader import Snapshot
        self.play(HeroSelected("Vanessa"))
        self.assertIsNotNone(self.ctx.menu_data())
        self.ctx.overlay = mock.Mock()
        for state in ("EndRunDefeat", "EndRunVictory"):
            self.ctx.handle_snapshot(Snapshot(state, None, ()))
            self.assertIsNone(self.ctx.menu_data(), state)
        self.ctx.handle_snapshot(Snapshot(None, None, ()))  # back on the menu
        self.assertIsNotNone(self.ctx.overlay.show_menu.call_args.args[0])
        self.ctx.handle_snapshot(None)  # the reader went off
        self.assertIsNone(self.ctx.overlay.show_menu.call_args.args[0])

    def test_menu_panel_hides_once_a_runs_board_is_up_before_the_log_says_so(self) -> None:
        """Owner's recording, 2026-10-15: the panel flashed on a new run's first board for ~0.4 s - the loading
        screen had closed, the log hadn't said the run started."""
        self.play(HeroSelected("Vanessa"))
        self.ctx.handle_board_open(True)
        self.assertIsNone(self.ctx.menu_data())
        self.assertFalse(self.ctx.on_menu)
        self.ctx.handle_board_open(None)  # unreadable: the panel isn't held back by it
        self.assertIsNotNone(self.ctx.menu_data())
        self.ctx.handle_board_open(False)  # the main menu
        self.assertIsNotNone(self.ctx.menu_data())
        self.assertTrue(self.ctx.on_menu)

    def test_menu_panel_from_memory_s_hero_with_no_log_line(self) -> None:
        """Owner, 2026-12-23 (patch 1.0.13638): "There is NO way to tell that karnok was the one unlocked" - the log
        no longer names a picked hero, so the panel never showed. Memory's menu hero (Reader.menu_hero) fills it."""
        self.assertIsNone(self.ctx.menu_data())  # no hero known: no panel (the bug)
        self.ctx.handle_menu_hero("Dooley")  # not unlocked in this seed
        data = self.ctx.menu_data()
        self.assertEqual((data["picked"], data["warning"]), ("Dooley", "DOOLEY IS LOCKED - pick another hero"))
        self.ctx.handle_menu_hero("Vanessa")
        self.assertEqual(self.ctx.menu_data()["warning"], None)
        self.ctx.handle_menu_hero(None)  # not readable for a moment: the panel keeps what it had
        self.assertEqual(self.ctx.menu_data()["picked"], "Vanessa")
        # a run: the game builds a new menu afterwards, so the old pick is forgotten until memory finds the new one
        self.play(RunStarted("Vanessa"), RunEnded(False, 1))
        self.assertIsNone(self.ctx.menu_hero)

    def test_run_shows_hero_day_and_goal(self) -> None:
        self.play(RunStarted("Vanessa"), DayReached(2))
        text, warning, _ = self.ctx.status_line()
        self.assertFalse(warning)
        self.assertIn("Vanessa: day 2/15", text)
        self.assertNotIn("next", text)  # what's left to check is PopTracker's job
        self.assertIn("Goal 0/2", text)

    def test_nothing_about_the_run_shows_on_the_main_menu(self) -> None:
        """Owner, 2026-10-14: "you cant even concede a run on that screen so it is not worthwhile to have anything
        pertaining to a current run on the main menu" - a run open behind Resume, holding a locked card."""
        from unittest import mock
        self.ctx.overlay = mock.Mock()
        self.play(RunStarted("Vanessa"), DayReached(2))
        self.ctx.run["held"] = {"x": LOCKED.guid}
        self.ctx.handle_on_menu(True)
        self.assertNotIn("day 2", self.ctx.status_line()[0])
        self.assertIsNone(self.ctx.overlay.show_locked.call_args.args[0])
        self.ctx.handle_on_menu(False)  # Resume
        self.assertIn("Vanessa: day 2/15", self.ctx.status_line()[0])
        self.assertIn("CHECKS ARE BLOCKED", self.ctx.overlay.show_locked.call_args.args[0])

    def test_no_connection_warns(self) -> None:
        """Owner, 2026-10-01: warn when the client isn't connected to the multiworld."""
        self.ctx.slot_data = {}
        text, warning, big = self.ctx.status_line()
        self.assertTrue(warning)
        self.assertIn("NOT CONNECTED", text)

    def test_picking_a_locked_hero_warns(self) -> None:
        self.play(HeroSelected("Dooley"))
        text, warning, big = self.ctx.status_line()
        self.assertTrue(warning and big)
        self.assertIn("DOOLEY IS LOCKED", text)
        self.assertIn("HEROES YOU CAN PLAY", text)
        self.assertNotIn("   Dooley", text)
        self.play(HeroSelected("Vanessa"))
        self.assertFalse(self.ctx.status_line()[1])

    def test_picking_random_warns_too(self) -> None:
        """Owner, 2026-10-01: Random is an option in character select now, and it can roll a locked hero."""
        self.play(HeroSelected("Random"))
        text, warning, big = self.ctx.status_line()
        self.assertTrue(warning and big)
        self.assertIn("RANDOM can pick a locked hero", text)
        self.assertIn("HEROES YOU CAN PLAY", text)

    def test_random_from_memory_names_the_heroes_it_could_roll_that_are_locked(self) -> None:
        from ..memreader import HeroPrefs
        self.play(HeroSelected("Vanessa"))
        self.ctx.handle_hero_prefs(HeroPrefs(True, frozenset()))
        data = self.ctx.menu_data()
        self.assertEqual(data["picked"], "Random")
        self.assertIn("RANDOM can pick", data["warning"])
        self.assertIn("Dooley", data["warning"])  # in the multiworld but locked
        self.assertIn("Mak", data["warning"])  # not in this multiworld

    def test_random_that_can_only_roll_unlocked_heroes_is_fine(self) -> None:
        from ..data import HEROES
        from ..memreader import HeroPrefs
        self.play(HeroSelected("Vanessa"))
        # PlayerPreferences names the heroes the game's way ("Hero8" = The Dragons)
        excluded = {h for h in HEROES if h not in ("Vanessa", "The Dragons")} | {"Hero8"}
        self.ctx.handle_hero_prefs(HeroPrefs(True, frozenset(excluded)))
        data = self.ctx.menu_data()
        self.assertIsNone(data["warning"])
        self.assertIn("Random is on", data["note"])

    def test_every_hero_tile_counts_its_unlocked_cards(self) -> None:
        self.play(HeroSelected("Vanessa"))
        vanessa = next(h for h in self.ctx.menu_data()["heroes"] if h["name"] == "Vanessa")
        self.assertEqual(vanessa["cards_unlocked"], vanessa["cards"] - 1)  # LOCKED is one of Vanessa's cards

    def test_menu_lists_checks_done_and_in_logic(self) -> None:
        """Vanessa has no locked items in this test seed, so every check (days 1-15, PvP, 2 monsters a day,
        10 wins) is in logic: 15 * 4 + 1 = 61. Nothing done yet."""
        self.ctx.slot_data.update(logic={"day_10": 15, "last_day": 15, "diamond": 10, "legendary": 20}, lock_items=[])
        self.play(HeroSelected("Vanessa"))
        self.assertIn("   Vanessa   0 / 61", self.ctx.status_line()[0])
        self.ctx.stored_data[self.ctx.sent_key()] = [location_name_to_id[day_location("Vanessa", 1)]]
        self.assertIn("   Vanessa   1 / 61", self.ctx.status_line()[0])

    def test_locked_items_keep_late_checks_out_of_logic(self) -> None:
        """With 20 of Vanessa's cards locked and none received, day 8+ checks aren't in logic yet (days 1-7:
        reach, 2 monsters = 21, plus PvP days 1-6 = 6 -> 27)."""
        vanessa = [BASE_ID + c.ap_id for c in CARDS if c.hero == "Vanessa" and c.shop][:20]
        self.ctx.slot_data.update(logic={"day_10": 15, "last_day": 15, "diamond": 10, "legendary": 20}, lock_items=vanessa)
        self.play(HeroSelected("Vanessa"))
        self.assertIn("   Vanessa   0 / 27", self.ctx.status_line()[0])

    def test_buying_a_locked_card_pops_up_nothing_the_notice_says_it(self) -> None:
        """Owner, 2026-11-12: the "SELL IT NOW" pop-ups go - the notice at the top right already says it."""
        self.ctx.overlay = mock.Mock()
        self.play(RunStarted("Vanessa"), CardGained(LOCKED.guid, "itm_x", True))
        texts = [c.args[0] for c in self.ctx.overlay.toast.call_args_list]
        self.assertFalse([t for t in texts if "SELL" in t and "is locked" in t])
        self.assertIn(LOCKED.name, str(self.ctx.overlay.show_locked.call_args))

    def test_blocked_check_pops_up_at_once(self) -> None:
        self.ctx.overlay = mock.Mock()
        self.play(RunStarted("Vanessa"), CardGained(LOCKED.guid, "itm_x", False), DayReached(2))
        texts = [c.args[0] for c in self.ctx.overlay.toast.call_args_list if c.args[0].startswith("CHECK NOT SENT")]
        self.assertEqual(texts, [f"CHECK NOT SENT: {day_location('Vanessa', 2)}"])


class TestItemPopUps(ClientTestBase):
    def send(self, receiving: int, item_id: int) -> list:
        self.ctx.overlay = mock.Mock()
        self.ctx.slot = 1
        self.ctx.player_names = {1: "Me", 2: "Friend"}
        self.ctx.slot_info = {1: NetworkSlot("Me", GAME, SlotType.player),
                              2: NetworkSlot("Friend", "Other", SlotType.player)}
        self.ctx.on_print_json({"type": "ItemSend", "receiving": receiving, "data": [{"text": "x"}],
                                "item": NetworkItem(item_id, 1, 1, 0)})
        return [c.args[0] for c in self.ctx.overlay.toast.call_args_list]

    def test_item_sent_to_another_player_pops_up(self) -> None:
        texts = self.send(2, 123)
        self.assertEqual(len(texts), 1)
        self.assertTrue(texts[0].startswith("SENT: ") and texts[0].endswith(" to Friend"))

    def test_unlocks_say_found_from_your_world_and_received_from_whose(self) -> None:
        """Owner, 2026-10-02: no "(from your own world)" - FOUND for yours, RECEIVED ... from X for anyone else's."""
        self.send(1, 123)  # sets the slots up
        self.ctx.overlay.reset_mock()
        unlock = BASE_ID + LOCKED.ap_id
        self.ctx.on_package("ReceivedItems", {"index": 1, "items": [NetworkItem(unlock, 1, 1, 0),
                                                                     NetworkItem(unlock, 1, 2, 0)]})
        calls = [c for c in self.ctx.overlay.toast.call_args_list]
        self.assertEqual([c.args[0] for c in calls], [f"FOUND: {LOCKED.name}", f"RECEIVED: {LOCKED.name} from Friend"])
        self.assertEqual(calls[0].kwargs["cards"], (f"{LOCKED.guid}@{LOCKED.tier}",))  # in its frame (2026-11-13)

    def test_every_pop_up_shows_all_its_pictures(self) -> None:
        """Owner, 2026-11-12: pictures for ALL unlockables - a hero's card, a merchant's/event's/level-up's own
        picture, Event Rarity Progression's events (one each), and a symbol for the rest."""
        from ..data import EVENTS
        from ..encounters import RARITY_STAGES
        from ..items import ENCOUNTER_UNLOCKS, EVENT_RARITY_ID, LOCK_BYPASS_ID, SELL_TRAP_ID
        from ..data import CARDS_BY_GUID
        self.assertEqual(self.ctx.item_pictures(item_name_to_id["Hero: Vanessa"]), ("hero:Vanessa",))
        # owner 2026-11-13: in its rarity's frame - once, in the lowest rarity it comes in ("Once, lowest rarity")
        armory_event = "7c179f37-5845-4041-b123-0c7da0fdabbd"  # Armory, one of its templates
        armory = next(i for i, gs in ENCOUNTER_UNLOCKS.items() if armory_event in gs)
        guids = ENCOUNTER_UNLOCKS[armory]
        self.assertGreater(len({EVENTS[g]["tier"] for g in guids}), 1)  # Bronze to Diamond
        self.assertEqual(self.ctx.item_pictures(armory), (f"{min(guids)}@Bronze",))
        single = next(i for i, gs in ENCOUNTER_UNLOCKS.items()
                      if len({EVENTS[g]["tier"] for g in gs if g in EVENTS}) == 1 and not EVENTS[min(gs)]["level_up"])
        self.assertEqual(self.ctx.item_pictures(single),
                         (f"{min(ENCOUNTER_UNLOCKS[single])}@{EVENTS[min(ENCOUNTER_UNLOCKS[single])]['tier']}",))
        self.assertEqual(self.ctx.item_pictures(SELL_TRAP_ID), (f"item-{SELL_TRAP_ID}",))
        diamond = self.ctx.item_pictures(EVENT_RARITY_ID, 0)
        self.assertTrue(diamond)
        self.assertTrue(all(EVENTS.get(g, {}).get("tier") == RARITY_STAGES[0] or
                            any(EVENTS.get(x, {}).get("tier") == RARITY_STAGES[0] for i, gs in ENCOUNTER_UNLOCKS.items()
                                if g in gs for x in gs) for g in (key.split("@")[0] for key in diamond)))
        self.assertEqual(len(diamond), len(set(diamond)))  # one picture per event
        self.assertTrue(all(key.endswith("@Diamond") for key in diamond))  # in the frame this copy unlocks
        self.assertEqual(self.ctx.item_pictures(EVENT_RARITY_ID, len(RARITY_STAGES)), (f"item-{LOCK_BYPASS_ID}",))
        pack = item_name_to_id["Pack: Chill Out"]
        cards = self.ctx.item_pictures(pack)
        self.assertGreater(len(cards), 3)  # every card, never "+ N more"
        self.assertTrue(all(key == f"{key.split('@')[0]}@{CARDS_BY_GUID[key.split('@')[0]].tier}" for key in cards))

    def test_an_old_seeds_filler_still_pops_up_with_its_name_and_picture(self) -> None:
        """Owner 2026-12-23: no filler in new seeds, "And still work with past seeds" - a v0.9.5 seed's Spare Change
        (id BASE + 200) is named and pictured, never "Unknown item"."""
        spare = BASE_ID + 200
        self.assertEqual(self.send(1, spare), ["FOUND: Spare Change"])
        self.assertEqual(self.ctx.item_pictures(spare), (f"item-{spare}",))

    def test_own_unlock_is_not_announced_twice(self) -> None:
        self.assertEqual(self.send(1, BASE_ID + LOCKED.ap_id), [])  # the UNLOCKED pop-up covers it

    def test_item_received_from_another_player_names_them(self) -> None:
        self.ctx.overlay = mock.Mock()
        self.ctx.slot = 1
        self.ctx.player_names = {1: "Me", 2: "Friend"}
        self.ctx.slot_info = {1: NetworkSlot("Me", GAME, SlotType.player),
                              2: NetworkSlot("Friend", "Other", SlotType.player)}
        self.ctx.on_print_json({"type": "ItemSend", "receiving": 1, "data": [{"text": "x"}],
                                "item": NetworkItem(123, 1, 2, 0)})  # an id with no pop-up of its own
        self.assertEqual([c.args[0] for c in self.ctx.overlay.toast.call_args_list],
                         ["RECEIVED: Unknown item (ID: 123) from Friend"])


class TestNewRunIsACleanSlate(ClientTestBase):
    def test_nothing_carries_over_after_a_lost_run(self) -> None:
        self.play(RunStarted("Vanessa"), CardGained(LOCKED.guid, "itm_x", False), PvPFought(1, False))
        self.ctx.on_deathlink({"time": 1.0, "source": "Friend", "cause": "Friend fell."})
        self.play(RunEnded(False, 1), RunStarted("Vanessa"))
        self.assertIsNone(self.ctx.blocked_reason())
        self.assertEqual(self.ctx.run["held"], {})

    def test_nothing_carries_over_when_the_old_run_ended_unseen(self) -> None:
        """e.g. the run was conceded while the client was closed: the next run start still resets everything."""
        self.play(RunStarted("Vanessa"), CardGained(LOCKED.guid, "itm_x", False), RunStarted("Vanessa"),
                  DayReached(1))
        self.assertIsNone(self.ctx.blocked_reason())
        self.assertTrue(self.was_sent(day_location("Vanessa", 1)))


class TestDeathLinkTriggers(ClientTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.ctx.tags = self.ctx.tags | {"DeathLink"}
        self.deaths = []

        async def fake_death(text=""):
            self.deaths.append(text)
        self.ctx.send_death = fake_death

    def test_concede_does_not_send_when_turned_off(self) -> None:
        self.ctx.slot_data["death_link_on_concede"] = False
        self.play(RunStarted("Vanessa"), RunEnded(False, 3, conceded=True))
        self.assertEqual(self.deaths, [])

    def test_concede_sends_when_enabled(self) -> None:
        self.ctx.slot_data["death_link_on_concede"] = True
        self.play(RunStarted("Vanessa"), RunEnded(False, 3, conceded=True))
        self.assertEqual(len(self.deaths), 1)

    def test_message_names_the_player_and_fits_the_hero_and_situation(self) -> None:
        from ..deathlink_lines import HEROES, SHARED
        self.ctx.player_names = {self.ctx.slot: "Sulldog"}
        wins = [PvPFought(day, True) for day in range(1, 9)]  # 8 wins: a "late" loss
        self.play(RunStarted("Vanessa"), *wins, PvPFought(12, False), RunEnded(False, 12))
        late = [line.format(player="Sulldog", wins="8 wins") for line in HEROES["Vanessa"]["late"] + SHARED["late"]
                + SHARED["any"]]
        self.assertIn(self.deaths[0], late)

    def test_a_run_lost_without_a_win_is_trash(self) -> None:
        self.ctx.player_names = {self.ctx.slot: "Sulldog"}
        self.play(RunStarted("Vanessa"), PvPFought(7, False), RunEnded(False, 7))
        self.assertEqual(self.deaths, ["Trash is tragedy... so is Sulldog. 0 Wins."])

    def test_run_lost_sends_once(self) -> None:
        self.play(RunStarted("Vanessa"), PvPFought(2, False), PvPFought(3, False), RunEnded(False, 3))
        self.assertEqual(len(self.deaths), 1)

    def fight(self, losses: int, prestige: int, state: str = "PVPCombat") -> None:
        """One memory reading during the day's PvP fight (Run.Losses, prestige stat)."""
        from ..memreader import Snapshot

        async def run():
            self.ctx.handle_snapshot(Snapshot(state, None, (), losses=losses, prestige=prestige))
            await asyncio.sleep(0)
        self.await_(run())

    def test_lost_run_sends_when_the_loss_is_counted_not_on_continue(self) -> None:
        """Owner 2026-09-30 (built 2026-10-06 after a v0.9.0 game only sent on Continue)."""
        self.play(RunStarted("Vanessa"), DayReached(5))
        self.fight(2, 3, "Choice")
        self.fight(3, 0)  # the replay ended: still on the fight screen, no log line yet
        self.assertEqual(len(self.deaths), 1)
        self.play(RunEnded(False, 5))  # Continue pressed: the log's run end sends nothing more
        self.assertEqual(len(self.deaths), 1)

    def test_a_lost_fight_with_prestige_left_never_sends(self) -> None:
        self.play(RunStarted("Vanessa"))
        self.fight(0, 25)
        self.fight(1, 22)
        self.assertEqual(self.deaths, [])

    def test_prestige_at_0_outside_a_fight_is_no_loss(self) -> None:
        """A concede is the log's to judge (death_link_on_concede): memory only counts a loss on the fight screen."""
        self.ctx.slot_data["death_link_on_concede"] = False
        self.play(RunStarted("Vanessa"))
        self.fight(2, 5, "Choice")
        self.fight(3, 0, "Choice")
        self.play(RunEnded(False, 4, conceded=True))
        self.assertEqual(self.deaths, [])

    def test_a_no_screen_reading_between_cant_hide_the_loss(self) -> None:
        """Review 2026-10-06: a reading with no screen, or Losses read a moment before prestige, came between."""
        from ..memreader import Snapshot
        self.play(RunStarted("Vanessa"))
        self.fight(2, 3, "Choice")
        self.ctx.handle_snapshot(Snapshot(None, None, ()))
        self.fight(3, 1)  # losses already up, prestige not yet down
        self.fight(3, 0)
        self.assertEqual(len(self.deaths), 1)

    def test_leaving_the_lost_run_by_conceding_sends_nothing_more(self) -> None:
        self.ctx.slot_data["death_link_on_concede"] = True
        self.play(RunStarted("Vanessa"))
        self.fight(2, 3, "Choice")
        self.fight(3, 0)
        self.play(RunEnded(False, 5, conceded=True))
        self.assertEqual(len(self.deaths), 1)

    def test_a_deathlink_received_after_the_loss_is_a_dodge(self) -> None:
        self.play(RunStarted("Vanessa"))
        self.fight(2, 3, "Choice")
        self.fight(3, 0)
        self.ctx.on_deathlink({"time": 1.0, "source": "Friend", "cause": "Friend fell."})
        self.assertEqual(self.ctx.deathlinks_received, 0)
        self.assertFalse(self.ctx.run.get("deathlink_owed"))

    def test_nothing_is_judged_while_disconnected(self) -> None:
        self.play(RunStarted("Vanessa"))
        self.fight(2, 3, "Choice")
        slot_data, self.ctx.slot_data = self.ctx.slot_data, {}
        self.fight(3, 0)
        self.ctx.slot_data = slot_data
        self.assertEqual(self.deaths, [])
        self.play(RunEnded(False, 6))  # the log's run end sends it once connected again
        self.assertEqual(len(self.deaths), 1)

    def test_the_log_still_sends_when_memory_missed_the_loss(self) -> None:
        self.play(RunStarted("Vanessa"))
        self.fight(2, 3, "Choice")
        self.play(RunEnded(False, 6))
        self.assertEqual(len(self.deaths), 1)

    def test_losing_single_fights_never_sends(self) -> None:
        self.play(RunStarted("Vanessa"), PvPFought(1, False))  # lost: prestige lost, run goes on
        self.assertEqual(self.deaths, [])

    def test_deathlink_notice_stays_until_the_run_ends(self) -> None:
        """Owner, 2026-10-02: no Done button - the notice "only goes away on concede"."""
        self.ctx.overlay = mock.Mock()
        self.play(RunStarted("Vanessa"))
        self.ctx.on_deathlink({"time": 1.0, "source": "Friend", "cause": "Friend fell."})
        self.play(DayReached(2))
        shown = [c.args[0] for c in self.ctx.overlay.show_deathlink.call_args_list]
        self.assertEqual(shown, ["Friend fell."])  # once, and nothing took it down mid-run
        self.play(RunEnded(False, 2, conceded=True))
        self.assertIsNone(self.ctx.overlay.show_deathlink.call_args.args[0])

    def test_conceding_because_of_a_received_deathlink_never_echoes(self) -> None:
        self.ctx.slot_data["death_link_on_concede"] = True
        self.play(RunStarted("Vanessa"))
        self.ctx.on_deathlink({"time": 1.0, "source": "Friend", "cause": "Friend fell."})
        self.play(RunEnded(False, 1, conceded=True))
        self.assertEqual(self.deaths, [])


class TestPatchTolerance(ClientTestBase):
    def test_unknown_monster_counts_as_bronze(self) -> None:
        self.play(RunStarted("Vanessa"), MonsterFought("99999999-9999-9999-9999-999999999999", 1, True))
        self.assertTrue(self.was_sent(monster_location("Vanessa", 1, "Bronze")))
        self.assertFalse(self.was_sent(monster_location("Vanessa", 1, "Silver")))
        self.assertIn("monster", self.ctx.notices_shown)

    def test_unknown_card_is_never_locked(self) -> None:
        self.play(RunStarted("Vanessa"), CardGained("99999999-9999-9999-9999-999999999999", "itm_new", True),
                  DayReached(2))
        self.assertIsNone(self.ctx.blocked_reason())
        self.assertEqual(self.ctx.notices_shown, set())  # owner, 2026-10-02: nothing to say about it

    def test_newer_game_version_warns_once(self) -> None:
        from ..logparser import GameVersion
        self.play(GameVersion("9.9.99999"), GameVersion("9.9.99999"))
        self.assertIn("version", self.ctx.notices_shown)


class TestSellTraps(ClientTestBase):
    ITEM = next(c for c in CARDS if c.shop and c.hero == "Common" and c.guid != LOCKED.guid)

    def receive_trap(self) -> None:
        self.see_board()
        self.ctx.items_received.append(NetworkItem(item_name_to_id["Sell Trap"], 0, 0, 0))
        self.ctx.receive_traps()

    def test_trap_never_picks_what_memory_doesnt_see(self) -> None:
        """Owner 2026-11-30: a trap hit a used-up Tiny World Ticket (no "sold" line in the log, so the log still had
        it). "it has to be proven the item is still on the board to go into the sell trap"."""
        self.play(RunStarted("Vanessa"), CardGained(self.ITEM.guid, "itm_used", False),
                  CardGained(self.ITEM.guid, "itm_a", False))
        for _ in range(20):
            self.see_board("itm_a")  # the used-up one is gone from memory's board
            self.ctx.items_received.append(NetworkItem(item_name_to_id["Sell Trap"], 0, 0, 0))
            self.ctx.receive_traps()
            self.assertEqual([t["instance"] for t in self.ctx.run["traps"]], ["itm_a"])  # never itm_used
        self.see_board()  # memory sees both again: the next trap can take itm_used
        self.ctx.items_received.append(NetworkItem(item_name_to_id["Sell Trap"], 0, 0, 0))
        self.ctx.receive_traps()
        self.assertEqual({t["instance"] for t in self.ctx.run["traps"]}, {"itm_a", "itm_used"})

    def test_trap_waits_for_a_board_read(self) -> None:
        """No read (a fight, the reader off): the trap waits and lands on the next read (owner OK 2026-11-30)."""
        self.play(RunStarted("Vanessa"), CardGained(self.ITEM.guid, "itm_a", False), DayReached(2))
        self.ctx.read_board(None)
        self.ctx.items_received.append(NetworkItem(item_name_to_id["Sell Trap"], 0, 0, 0))
        self.ctx.receive_traps()
        self.assertEqual(self.ctx.run.get("traps", []), [])  # not dodged, not landed
        self.assertEqual(self.ctx.traps_seen, 0)
        self.see_board()
        self.assertEqual([t["instance"] for t in self.ctx.run["traps"]], ["itm_a"])
        self.assertEqual(self.ctx.traps_seen, 1)

    def test_a_failed_read_is_no_proof(self) -> None:
        """A fight screen, or a Run read that failed (no level), is no read: the trap waits."""
        from ..memreader import Snapshot
        self.play(RunStarted("Vanessa"), CardGained(self.ITEM.guid, "itm_a", False))
        for snapshot in (Snapshot("PVPCombat", None, (), level=1, board=((0, self.ITEM.guid, "itm_a"),)),
                         Snapshot("Encounter", None, ())):
            self.ctx.read_board(snapshot)
            self.assertIsNone(self.ctx.board_read)

    def test_no_proof_while_the_game_loads_a_saved_run(self) -> None:
        """Owner's log 2026-11-30: game restarted mid-run, two traps dodged on an empty board read 4 s before the game
        logged the resumed run. A saved run this game session hasn't resumed is no proof: the trap waits for it."""
        self.play(RunStarted("Vanessa"), CardGained(self.ITEM.guid, "itm_a", False), DayReached(2))
        self.ctx.log_session = "a new game session"  # the game was restarted; its log hasn't resumed the run yet
        self.ctx.items_received.append(NetworkItem(item_name_to_id["Sell Trap"], 0, 0, 0))
        self.ctx.receive_traps()
        from ..memreader import Snapshot
        self.ctx.read_board(Snapshot("Choice", None, (), level=1, board=()))  # the run not loaded yet: empty
        self.assertIsNone(self.ctx.board_read)
        self.assertEqual((self.ctx.traps_seen, self.ctx.run.get("traps", [])), (0, []))  # not dodged
        self.ctx.run["log"] = self.ctx.log_session  # what handle_run_started does on "Resumed"
        self.see_board()
        self.assertEqual([t["instance"] for t in self.ctx.run["traps"]], ["itm_a"])

    def test_a_target_that_vanishes_clears_the_trap(self) -> None:
        """Used up after the trap picked it: gone from memory for TRANSFORM_WAIT -> the trap is done (owner OK
        2026-11-30). Gone for less (a read between screens) changes nothing."""
        from ..client import TRANSFORM_WAIT
        self.play(RunStarted("Vanessa"), CardGained(self.ITEM.guid, "itm_a", False), DayReached(2))
        self.receive_trap()
        with mock.patch("time.monotonic", return_value=1000.0):
            self.see_board("itm_other")
        with mock.patch("time.monotonic", return_value=1000.0 + TRANSFORM_WAIT - 1):
            self.see_board("itm_other")
        self.assertEqual(len(self.ctx.run["traps"]), 1)  # not yet
        with mock.patch("time.monotonic", return_value=1000.0 + TRANSFORM_WAIT - 0.5):
            self.see_board()  # seen again: the clock restarts
        with mock.patch("time.monotonic", return_value=1000.0 + TRANSFORM_WAIT + 1):
            self.see_board("itm_other")
        self.assertEqual(len(self.ctx.run["traps"]), 1)
        with mock.patch("time.monotonic", return_value=1000.0 + 3 * TRANSFORM_WAIT):
            self.see_board("itm_other")
        self.assertEqual(self.ctx.run["traps"], [])
        self.play(DayReached(5))
        self.assertIsNone(self.ctx.blocked_reason())

    def test_trap_gives_two_days_then_blocks_until_sold(self) -> None:
        self.play(RunStarted("Vanessa"), CardGained(self.ITEM.guid, "itm_a", False), DayReached(2))
        self.receive_trap()  # day 2 + 2 days: sell before day 4 starts
        self.assertEqual(self.ctx.run["traps"][0]["deadline"], 4)
        self.play(MonsterFought(BRONZE_MONSTER, 2, True), DayReached(3))  # nothing blocked yet (no fight cost)
        self.assertTrue(self.was_sent(monster_location("Vanessa", 2, "Bronze")))
        self.assertTrue(self.was_sent(day_location("Vanessa", 3)))
        self.play(DayReached(4))  # the day's own check still counts, then the block starts
        self.assertTrue(self.was_sent(day_location("Vanessa", 4)))
        self.assertIn(self.ITEM.name.upper(), self.ctx.blocked_reason())
        self.play(MonsterFought(BRONZE_MONSTER, 4, True))
        self.assertFalse(self.was_sent(monster_location("Vanessa", 4, "Bronze")))
        self.play(CardSold("itm_a"), DayReached(5))
        self.assertIsNone(self.ctx.blocked_reason())
        self.assertTrue(self.was_sent(day_location("Vanessa", 5)))

    def test_trap_with_nothing_held_is_dodged(self) -> None:
        self.play(RunStarted("Vanessa"))
        self.receive_trap()
        self.play(CardGained(self.ITEM.guid, "itm_b", False), DayReached(9))
        self.assertEqual(self.ctx.run["traps"], [])
        self.assertIsNone(self.ctx.blocked_reason())

    def test_trap_skips_a_locked_card_you_already_have_to_sell(self) -> None:
        self.play(RunStarted("Vanessa"), CardGained(LOCKED.guid, "itm_locked", False))
        self.receive_trap()
        self.assertEqual(self.ctx.run["traps"], [])  # nothing else held: dodged
        self.play(CardGained(self.ITEM.guid, "itm_a", False))
        self.receive_trap()
        self.assertEqual([t["instance"] for t in self.ctx.run["traps"]], ["itm_a"])

    def test_trap_between_runs_is_dodged(self) -> None:
        self.play(RunStarted("Vanessa"), CardGained(self.ITEM.guid, "itm_a", False), RunEnded(False, 1))
        self.receive_trap()
        self.play(RunStarted("Vanessa"), CardGained(self.ITEM.guid, "itm_b", False), DayReached(9))
        self.assertEqual(self.ctx.run["traps"], [])

    def test_traps_are_not_repeated_when_items_are_resent(self) -> None:
        self.play(RunStarted("Vanessa"), CardGained(self.ITEM.guid, "itm_a", False))
        self.receive_trap()
        self.ctx.receive_traps()  # e.g. reconnect: the server resends everything
        self.assertEqual(len(self.ctx.run["traps"]), 1)

    def test_a_missed_deadline_blocks_after_a_restart_and_shows_in_red(self) -> None:
        """Owner, 2026-10-01: "make sure you are confident with the sell trap deadline check block"."""
        self.ctx.overlay = mock.Mock()
        self.play(RunStarted("Vanessa"), CardGained(self.ITEM.guid, "itm_a", False), DayReached(2))
        self.receive_trap()
        title, lines, blocked = self.ctx.overlay.show_locked.call_args.args[:2] + (
            self.ctx.overlay.show_locked.call_args.kwargs["blocked"],)
        self.assertEqual((title, blocked), ("SELL TRAP", False))  # a warning first, not a block
        self.assertIn(f"sell {self.ITEM.name} before the end of day 3", lines[0])
        self.ctx.save_state()
        self.ctx.load_state()  # the client restarts mid-trap: the trap is still there
        self.play(DayReached(5))  # days can be skipped past the deadline
        title = self.ctx.overlay.show_locked.call_args.args[0]
        self.assertEqual(title, f"CHECKS ARE BLOCKED UNTIL {self.ITEM.name.upper()} IS SOLD")
        self.assertTrue(self.ctx.overlay.show_locked.call_args.kwargs["blocked"])
        self.assertTrue(self.ctx.overlay.show_locked.call_args.kwargs["trap"])  # the skull, owner 2026-10-01
        self.play(MonsterFought(BRONZE_MONSTER, 5, True))
        self.assertFalse(self.was_sent(monster_location("Vanessa", 5, "Bronze")))
        self.play(CardSold("itm_a"))
        self.assertIsNone(self.ctx.blocked_reason())
        self.assertIsNone(self.ctx.overlay.show_locked.call_args.args[0])  # the banner goes

    def test_a_trapped_card_that_transforms_must_still_be_sold(self) -> None:
        """The old card can't be sold once it's transformed: the trap follows it, or a missed deadline would block
        the rest of the run."""
        from ..logparser import CardTransformed
        self.play(RunStarted("Vanessa"), CardGained(self.ITEM.guid, "itm_a", False), DayReached(2))
        self.receive_trap()
        self.play(CardTransformed("itm_a", "itm_b"), DayReached(4))
        self.assertIn(f"WHAT {self.ITEM.name.upper()} TURNED INTO", self.ctx.blocked_reason())
        self.play(CardSold("itm_b"))
        self.assertIsNone(self.ctx.blocked_reason())

    def test_new_run_clears_old_traps(self) -> None:
        self.play(RunStarted("Vanessa"), CardGained(self.ITEM.guid, "itm_a", False))
        self.receive_trap()
        self.play(RunEnded(False, 1), RunStarted("Vanessa"), DayReached(9))
        self.assertIsNone(self.ctx.blocked_reason())


class TestLockBypass(ClientTestBase):
    OTHER = next(c for c in CARDS if c.shop and c.hero == "Vanessa" and c.guid != LOCKED.guid)

    def setUp(self) -> None:
        super().setUp()
        self.ctx.slot_data["lock_items"].append(BASE_ID + self.OTHER.ap_id)

    def receive_bypass(self) -> None:
        self.ctx.items_received.append(NetworkItem(item_name_to_id["Lock Bypass"], 0, 0, 0))

    def test_a_bypass_is_never_used_by_itself(self) -> None:
        self.receive_bypass()
        self.play(RunStarted("Vanessa"), CardGained(LOCKED.guid, "itm_x", True))
        self.assertIn(LOCKED.name.upper(), self.ctx.blocked_reason())  # held and blocking, as without a bypass
        self.assertEqual(self.ctx.bypasses_ready(), 1)

    def test_held_card_and_its_copies_are_allowed_for_the_run(self) -> None:
        self.receive_bypass()
        self.play(RunStarted("Vanessa"), CardGained(LOCKED.guid, "itm_x", True), CardGained(LOCKED.guid, "itm_y", True))
        self.ctx.use_bypass(LOCKED.guid)
        self.play(DayReached(2))
        self.assertIsNone(self.ctx.blocked_reason())
        self.assertTrue(self.was_sent(day_location("Vanessa", 2)))
        self.assertEqual(self.ctx.bypasses_ready(), 0)
        self.play(CardSold("itm_x"), CardSold("itm_y"), CardGained(LOCKED.guid, "itm_z", True))  # sold and bought back
        self.assertIsNone(self.ctx.blocked_reason())

    def test_only_a_held_card_can_be_bypassed(self) -> None:
        """User, 2026-09-30: only when an item in your inventory is blocked."""
        self.receive_bypass()
        self.play(RunStarted("Vanessa"))
        self.ctx.use_bypass(LOCKED.guid)  # not held
        self.assertEqual(self.ctx.bypasses_ready(), 1)
        self.play(CardGained(LOCKED.guid, "itm_x", True))
        self.assertIsNotNone(self.ctx.blocked_reason())

    def test_one_bypass_covers_one_card(self) -> None:
        self.receive_bypass()
        self.play(RunStarted("Vanessa"), CardGained(LOCKED.guid, "itm_x", True),
                  CardGained(self.OTHER.guid, "itm_o", True))
        self.ctx.use_bypass(LOCKED.guid)
        self.ctx.use_bypass(self.OTHER.guid)  # none left: ignored
        reason = self.ctx.blocked_reason()
        self.assertIn(self.OTHER.name.upper(), reason)
        self.assertNotIn(LOCKED.name.upper(), reason)

    def test_new_run_locks_the_card_again_and_keeps_unused_bypasses(self) -> None:
        self.receive_bypass()
        self.receive_bypass()
        self.play(RunStarted("Vanessa"), CardGained(LOCKED.guid, "itm_x", True))
        self.ctx.use_bypass(LOCKED.guid)
        self.play(RunEnded(False, 3), RunStarted("Vanessa"), CardGained(LOCKED.guid, "itm_y", True))
        self.assertIsNotNone(self.ctx.blocked_reason())
        self.assertEqual(self.ctx.bypasses_ready(), 1)

    def test_spent_bypasses_survive_a_restart(self) -> None:
        self.receive_bypass()
        self.play(RunStarted("Vanessa"), CardGained(LOCKED.guid, "itm_x", True))
        self.ctx.use_bypass(LOCKED.guid)
        self.ctx.load_state()
        self.assertEqual(self.ctx.bypasses_ready(), 0)
        self.assertEqual(self.ctx.run["bypassed"], [LOCKED.guid])

    def test_held_card_gets_a_bypass_button_only_while_one_is_ready(self) -> None:
        self.ctx.overlay = mock.Mock()
        self.play(RunStarted("Vanessa"), CardGained(LOCKED.guid, "itm_x", True))
        self.assertIsInstance(self.ctx.overlay.show_locked.call_args[0][1][0], str)  # no bypass: plain line
        self.receive_bypass()
        self.ctx.refresh_held()  # what receiving items does
        text, guid = self.ctx.overlay.show_locked.call_args[0][1][0]
        self.assertIn("SELL OR USE BYPASS", text)
        self.assertEqual(guid, LOCKED.guid)

    def test_count_shows_on_the_status_line_whenever_there_is_one(self) -> None:
        self.assertNotIn("Bypass", self.ctx.status_line()[0])
        self.receive_bypass()
        self.receive_bypass()
        self.assertIn("Lock Bypasses: 2", self.ctx.status_line()[0])  # not in a run
        self.play(RunStarted("Vanessa"))
        self.assertIn("Lock Bypasses: 2", self.ctx.status_line()[0])


class TestKeptIntoPvP(ClientTestBase):
    """Owner, 2026-11-09: "If you have a padlocked item for more than a day AKA when entering a PVP fight then the rest
    of the run is locked and you are forced to concede"; "Lock bypass will re-unlock the run and send the checks that
    were missed"; before that, checks pause while you hold it, as before; the warning shows "after the monster fight
    and before PVP", "the exact same notice ... bolder and surrounded by flames"."""
    from ..logparser import FightStarted as _Fight
    PVP, MONSTER_FIGHT = _Fight(True), _Fight(False)

    def receive_bypass(self) -> None:
        self.ctx.items_received.append(NetworkItem(item_name_to_id["Lock Bypass"], 0, 0, 0))
        self.ctx.refresh_held()

    def bypass_run(self) -> None:
        """The notice's Use Bypass button, as the client runs it: on the event loop (main: call_soon_threadsafe)."""
        async def press():
            self.ctx.use_bypass("forfeit")
            await asyncio.sleep(0.01)  # the held-back checks go out as a task
        self.await_(press())

    def hold_into_pvp(self) -> None:
        self.play(RunStarted("Vanessa"), CardGained(LOCKED.guid, "itm_x", True), MonsterFought(BRONZE_MONSTER, 1, True),
                  self.PVP, PvPFought(1, True), DayReached(2))

    def test_sold_before_the_pvp_fight_the_run_carries_on(self) -> None:
        self.play(RunStarted("Vanessa"), CardGained(LOCKED.guid, "itm_x", True), MonsterFought(BRONZE_MONSTER, 1, True))
        self.assertFalse(self.was_sent(monster_location("Vanessa", 1, "Bronze")))  # paused while held, as before
        self.play(CardSold("itm_x"), self.PVP, PvPFought(1, True), DayReached(2))
        self.assertIsNone(self.ctx.blocked_reason())
        self.assertTrue(self.was_sent(pvp_location("Vanessa", 1)))
        self.assertTrue(self.was_sent(day_location("Vanessa", 2)))

    def test_kept_into_the_pvp_fight_the_rest_of_the_run_is_locked(self) -> None:
        self.hold_into_pvp()
        self.assertIn("INTO A PVP FIGHT", self.ctx.blocked_reason())
        self.assertFalse(self.was_sent(pvp_location("Vanessa", 1)))
        self.assertFalse(self.was_sent(day_location("Vanessa", 2)))
        self.play(CardSold("itm_x"), DayReached(3))  # selling it afterwards doesn't bring the run back
        self.assertIn("INTO A PVP FIGHT", self.ctx.blocked_reason())
        self.assertFalse(self.was_sent(day_location("Vanessa", 3)))

    def test_receiving_the_cards_unlock_afterwards_doesnt_bring_it_back(self) -> None:
        self.hold_into_pvp()
        self.ctx.items_received.append(NetworkItem(BASE_ID + LOCKED.ap_id, 0, 0, 0))
        self.ctx.refresh_held()
        self.assertIn("INTO A PVP FIGHT", self.ctx.blocked_reason())

    def test_a_lock_bypass_brings_the_run_back_and_sends_what_was_missed(self) -> None:
        self.hold_into_pvp()
        self.play(CardSold("itm_x"), DayReached(3))
        self.receive_bypass()
        self.bypass_run()
        self.assertIsNone(self.ctx.blocked_reason())
        for name in (pvp_location("Vanessa", 1), day_location("Vanessa", 2), day_location("Vanessa", 3)):
            self.assertTrue(self.was_sent(name), name)
        self.assertEqual(self.ctx.bypasses_ready(), 0)
        self.play(DayReached(4))
        self.assertTrue(self.was_sent(day_location("Vanessa", 4)))

    def test_one_bypass_also_covers_the_card_still_held(self) -> None:
        self.hold_into_pvp()
        self.receive_bypass()
        self.bypass_run()
        self.assertIsNone(self.ctx.blocked_reason())
        self.assertTrue(self.was_sent(day_location("Vanessa", 2)))

    def test_no_bypass_ready_means_concede(self) -> None:
        self.ctx.overlay = mock.Mock()
        self.hold_into_pvp()
        self.ctx.use_bypass("forfeit")  # none to use: nothing happens
        self.assertIn("INTO A PVP FIGHT", self.ctx.blocked_reason())
        self.assertIn("CONCEDE THIS RUN", self.ctx.overlay.show_locked.call_args.args[1][0])

    def test_a_monster_fight_holding_it_is_not_the_pvp_fight(self) -> None:
        self.play(RunStarted("Vanessa"), CardGained(LOCKED.guid, "itm_x", True), self.MONSTER_FIGHT,
                  MonsterFought(BRONZE_MONSTER, 1, True), CardSold("itm_x"), DayReached(2))
        self.assertIsNone(self.ctx.blocked_reason())

    def test_a_card_bypassed_before_the_fight_is_fine(self) -> None:
        self.receive_bypass()
        self.play(RunStarted("Vanessa"), CardGained(LOCKED.guid, "itm_x", True))
        self.ctx.use_bypass(LOCKED.guid)
        self.play(self.PVP, PvPFought(1, True), DayReached(2))
        self.assertIsNone(self.ctx.blocked_reason())
        self.assertTrue(self.was_sent(day_location("Vanessa", 2)))

    def test_an_overdue_sell_trap_item_counts_too(self) -> None:
        item = TestSellTraps.ITEM
        self.play(RunStarted("Vanessa"), CardGained(item.guid, "itm_a", False), DayReached(2))
        self.see_board()
        self.ctx.items_received.append(NetworkItem(item_name_to_id["Sell Trap"], 0, 0, 0))
        self.ctx.receive_traps()  # sell before day 4 starts
        self.play(self.PVP, PvPFought(3, True), DayReached(4), self.PVP)  # day 4's fight: overdue
        self.assertIn("INTO A PVP FIGHT", self.ctx.blocked_reason())

    def test_it_survives_a_client_restart_and_a_new_run_starts_clean(self) -> None:
        self.hold_into_pvp()
        self.ctx.load_state()
        self.assertIn("INTO A PVP FIGHT", self.ctx.blocked_reason())
        self.play(RunEnded(False, 2, conceded=True), RunStarted("Vanessa"), DayReached(2))
        self.assertIsNone(self.ctx.blocked_reason())

    def test_the_flaming_warning_shows_from_the_monster_fight_to_the_pvp_fight(self) -> None:
        self.ctx.overlay = mock.Mock()
        danger = lambda: self.ctx.overlay.show_locked.call_args.kwargs.get("danger")  # noqa: E731
        self.play(RunStarted("Vanessa"), CardGained(LOCKED.guid, "itm_x", True))
        self.assertFalse(danger())  # before the monster fight: the usual notice
        self.play(MonsterFought(BRONZE_MONSTER, 1, False))  # won or lost, the PvP fight is next
        self.assertTrue(danger())
        self.assertIn("CHECKS ARE BLOCKED", self.ctx.overlay.show_locked.call_args.args[0])  # the same notice
        self.assertIn("OR THIS RUN IS LOST", self.ctx.overlay.show_locked.call_args.args[1][0])
        self.play(CardSold("itm_x"))
        self.assertIsNone(self.ctx.overlay.show_locked.call_args.args[0])  # sold: gone
        self.play(CardGained(LOCKED.guid, "itm_y", True))  # loot after the fight: back at once
        self.assertTrue(danger())
        self.play(self.PVP)
        self.assertFalse(danger())  # too late: the kept-into-PvP block instead

    def test_the_warning_beeps_once_a_day(self) -> None:
        self.ctx.overlay = mock.Mock()
        self.play(RunStarted("Vanessa"), CardGained(LOCKED.guid, "itm_x", True))
        with mock.patch.object(self.ctx, "beep") as beep:
            self.play(MonsterFought(BRONZE_MONSTER, 1, False))  # lost: no check refused, only the warning beeps
            self.ctx.refresh_held()
            self.ctx.refresh_held()
        self.assertEqual(beep.call_count, 1)


class TestUnblockCommand(ClientTestBase):
    def test_unblock_needs_confirm_and_then_clears_everything(self) -> None:
        from ..client import BazaarCommandProcessor
        self.play(RunStarted("Vanessa"), CardGained(LOCKED.guid, "itm_x", False))
        self.ctx.on_deathlink({"time": 1.0, "source": "Friend", "cause": "Friend fell."})
        commands = BazaarCommandProcessor(self.ctx)
        commands("/unblock")
        self.assertIsNotNone(self.ctx.blocked_reason())
        commands("/unblock confirm")
        self.assertIsNone(self.ctx.blocked_reason())
        self.play(DayReached(2))
        self.assertTrue(self.was_sent(day_location("Vanessa", 2)))

    def test_unblock_confirm_clears_every_kind_of_block(self) -> None:
        """Owner 2026-11-26: "unblock confirm gets rid of EVERY check blocker" (it had missed a run kept into a PvP
        fight). Each reason blocked_reason can give, on its own: it blocks, and /unblock confirm lifts it."""
        from ..client import BazaarCommandProcessor
        from ..data import EVENTS
        blocks = {"deathlink_owed": True, "concede_reason": "- TEST", "counting": False,
                  "event_blocks": [next(iter(EVENTS))], "forfeit": {"cards": [], "names": ["X"], "trap": True},
                  "held": {"itm_x": LOCKED.guid}, "traps": [{"instance": "itm_x", "guid": LOCKED.guid, "deadline": 0}]}
        for key, value in blocks.items():
            with self.subTest(block=key):
                self.play(RunStarted("Vanessa"), CardGained(LOCKED.guid, "itm_x", False))
                self.ctx.run.update(held={})
                self.ctx.run[key] = value
                self.assertIsNotNone(self.ctx.blocked_reason())
                BazaarCommandProcessor(self.ctx)("/unblock confirm")
                self.assertIsNone(self.ctx.blocked_reason())


class TestDeathLinkCommand(ClientTestBase):
    """Owner, 2026-10-02: /deathlink turns DeathLink on or off from the client, like other games' clients."""

    def settle(self) -> None:
        for _ in range(3):
            self.await_(asyncio.sleep(0))

    def test_toggles_and_outlives_a_reconnect(self) -> None:
        from ..client import BazaarCommandProcessor
        processor = BazaarCommandProcessor(self.ctx)

        def commands(text: str) -> None:  # typed commands run inside the client's event loop
            async def run():
                processor(text)
            self.await_(run())
        commands("/deathlink")
        self.settle()
        self.assertIn("DeathLink", self.ctx.tags)
        self.ctx.send_death = mock.AsyncMock()
        self.play(RunStarted("Vanessa"), RunEnded(False, 7))
        self.ctx.send_death.assert_called_once()  # the lost run's DeathLink went out
        commands("/deathlink")
        self.settle()
        self.assertNotIn("DeathLink", self.ctx.tags)
        async def reconnect():  # packages arrive inside the event loop too
            self.ctx.on_package("Connected", {"slot_data": {**self.ctx.slot_data, "death_link": True}})
        self.await_(reconnect())
        self.settle()
        self.assertNotIn("DeathLink", self.ctx.tags)  # the YAML says on, but /deathlink said off this session


class TestHints(ClientTestBase):
    def test_hint_for_a_locked_card_is_shown(self) -> None:
        self.ctx.team, self.ctx.slot = 0, 1
        self.ctx.player_names = {1: "Me", 2: "Friend"}
        self.ctx.location_names.lookup_in_slot = lambda location, slot=None: "Crossroads Chest"
        self.ctx.stored_data["_read_hints_0_1"] = [
            {"receiving_player": 1, "finding_player": 2, "location": 77, "item": BASE_ID + LOCKED.ap_id,
             "found": False}]
        self.assertEqual(self.ctx.locked_card_hints(), {LOCKED.guid: "Friend's Crossroads Chest"})
        self.ctx.stored_data["_read_hints_0_1"][0]["found"] = True  # once found, it's no longer a pointer
        self.assertEqual(self.ctx.locked_card_hints(), {})


class TestWhereNeedsAHint(ClientTestBase):
    def test_where_without_a_hint_reveals_nothing_and_asks_nothing(self) -> None:
        from ..client import BazaarCommandProcessor
        self.ctx.team, self.ctx.slot = 0, 1
        self.ctx.stored_data["_read_hints_0_1"] = []
        said = []
        self.ctx.send_msgs = mock.AsyncMock(side_effect=lambda msgs: said.extend(msgs))
        BazaarCommandProcessor(self.ctx)(f"/where {LOCKED.name}")
        self.assertEqual(said, [])  # no automatic !hint


class TestRunIdentity(ClientTestBase):
    """Which run is which (review 2026-09-29): the log has no run ids, so a new run with the same hero must never
    inherit the old run's blocks or day, and a run resumed after a game restart must keep its real day."""

    def setUp(self) -> None:
        super().setUp()
        self.ctx.log_path = os.path.join(self.tmp.name, "Player.log")
        self.ctx.log_session = "10:00:00.000"
        self.ctx.slot = 1
        self.ctx.room_seed = "seed"

    def test_new_run_after_an_unseen_loss_starts_clean(self) -> None:
        self.play(RunStarted("Vanessa", 0), DayReached(1), DayReached(2))
        self.ctx.position = {"log": self.ctx.log_session, "events": 3}  # where the live loop had got to
        self.ctx.on_deathlink({"time": 1.0, "source": "Friend", "cause": "Friend fell."})
        # client closed; the run was lost; client opened again at the menu of the same game session
        self.parser.in_run = False
        self.await_(catch_up(self.ctx, self.parser, [RunStarted("Vanessa", 0), DayReached(1), DayReached(2),
                                                     RunEnded(False, 2)]))
        self.assertFalse(self.ctx.run["active"])
        self.play(RunStarted("Vanessa", 1), DayReached(1), DayReached(2))
        self.assertIsNone(self.ctx.blocked_reason())
        self.assertEqual(self.ctx.run["day"], 2)  # not the old run's day

    def test_same_hero_later_run_in_the_same_log_is_new(self) -> None:
        self.play(RunStarted("Vanessa", 0), DayReached(1))
        self.ctx.on_deathlink({"time": 1.0, "source": "Friend", "cause": "Friend fell."})
        self.play(RunStarted("Vanessa", 1), DayReached(1))
        self.assertIsNone(self.ctx.blocked_reason())

    def write_prev_log(self, lines) -> None:
        with open(os.path.join(self.tmp.name, "Player-prev.log"), "w", encoding="utf-8") as f:
            f.write("\n".join(["[10:00:00.000] [Boot] start"] + lines) + "\n")

    def test_resumed_after_a_game_restart_keeps_the_real_day(self) -> None:
        self.play(RunStarted("Vanessa", 0), *[DayReached(d) for d in range(1, 7)])
        self.write_prev_log(["[10:00:01.000] [StartRunAppState] Run initialization finalized."])  # never finished
        self.ctx.log_session = "11:00:00.000"  # the game was restarted
        self.sent.clear()
        self.play(RunStarted("Vanessa", 0), DayReached(1), DayReached(2), PvPFought(2, True))
        self.assertEqual(self.ctx.run["day"], 7)
        self.assertTrue(self.was_sent(day_location("Vanessa", 7)))
        self.assertTrue(self.was_sent("Vanessa - Day 7 PvP Win"))
        self.assertFalse(self.was_sent("Vanessa - Day 2 PvP Win"))

    def test_resumed_with_no_hero_named_is_still_the_tracked_run(self) -> None:
        """Review 2026-12-23 (patch 1.0.13638): the log never names the hero, and memory isn't asked for a run that's
        over - a tracked run resumed after a game restart arrives "Unknown" and must still be the same run, or its
        checks are lost and what it owed (a DeathLink, held cards) is wiped."""
        self.play(RunStarted("Vanessa", 0), *[DayReached(d) for d in range(1, 7)])
        self.write_prev_log(["[10:00:01.000] [StartRunAppState] Run initialization finalized."])  # never finished
        self.ctx.log_session = "11:00:00.000"  # the game was restarted
        self.sent.clear()
        self.play(RunStarted("Unknown", 0), DayReached(1), DayReached(2))
        self.assertEqual((self.ctx.run["hero"], self.ctx.run["day"]), ("Vanessa", 7))
        self.assertTrue(self.was_sent(day_location("Vanessa", 7)))
        self.play(RunEnded(False, 2), RunStarted("Mak", 1))  # a hero that IS named and different: a new run
        self.assertEqual(self.ctx.run["hero"], "Mak")

    def test_a_game_closed_mid_fight_comes_back_a_day_later_and_the_client_catches_up(self) -> None:
        """Owner, 2026-10-06: closed the game during the day-1 PvP fight; it resumed on day 2 with the win counted
        (memory: Day 2, Victories 1) while the client said "Resumed your Karnok run on day 1"."""
        from ..memreader import Snapshot
        self.play(RunStarted("Vanessa", 0), DayReached(1))
        self.write_prev_log(["[10:00:01.000] [StartRunAppState] Run initialization finalized."])
        self.ctx.log_session = "11:00:00.000"
        self.sent.clear()
        self.play(RunStarted("Vanessa", 0), DayReached(1))

        async def reading():
            self.ctx.handle_snapshot(Snapshot("Choice", None, (), losses=0, prestige=25, day=2, victories=1))
            await asyncio.sleep(0.05)
        self.await_(reading())
        self.assertTrue(self.was_sent("Vanessa - Day 1 PvP Win"))
        self.assertTrue(self.was_sent(day_location("Vanessa", 2)))
        self.assertEqual((self.ctx.run["day"], self.ctx.run["wins"]), (2, 1))
        self.play(DayReached(2))  # the new log's next day is the game's day 3
        self.assertEqual(self.ctx.run["day"], 3)
        self.assertTrue(self.was_sent(day_location("Vanessa", 3)))

    def test_after_a_restart_a_finished_old_run_means_a_new_run(self) -> None:
        self.play(RunStarted("Vanessa", 0), *[DayReached(d) for d in range(1, 7)])
        self.ctx.on_deathlink({"time": 1.0, "source": "Friend", "cause": "Friend fell."})
        self.write_prev_log(["[10:00:01.000] [StartRunAppState] Run initialization finalized.",
                             "[10:00:02.000] [AppState] State changed from [ChoiceState] to [EndRunDefeatState]"])
        self.ctx.log_session = "11:00:00.000"
        self.play(RunStarted("Vanessa", 0), DayReached(1))
        self.assertEqual(self.ctx.run["day"], 1)
        self.assertIsNone(self.ctx.blocked_reason())


class TestSessionHygiene(ClientTestBase):
    def test_a_dropped_connection_pauses_the_watcher(self) -> None:
        self.ctx.reset_server_state()
        self.assertEqual(self.ctx.slot_data, {})

    def test_leaving_a_room_forgets_its_checks_and_goal(self) -> None:
        self.ctx.locations_checked = {1, 2}
        self.ctx.goal_sent = self.ctx.finished_game = True
        self.await_(self.ctx.disconnect())
        self.assertEqual((self.ctx.locations_checked, self.ctx.goal_sent, self.ctx.finished_game), (set(), False, False))

    def test_state_file_is_replaced_whole(self) -> None:
        self.ctx.room_seed, self.ctx.slot = "seed", 1
        self.play(RunStarted("Vanessa"))
        self.ctx.save_state()
        self.ctx.flush_state()  # written by the state writer thread
        folder = self.tmp.name
        self.assertTrue(os.path.exists(os.path.join(folder, "bazaar_client_state.json")))
        self.assertFalse(any(name.endswith(".tmp") for name in os.listdir(folder)))


class TestMissedRuns(ClientTestBase):
    """The client wasn't watching for a while (wifi out, client closed): what the game logged meanwhile still
    counts, as if it had been watching - but runs that ended meanwhile send no late DeathLink."""

    def setUp(self) -> None:
        super().setUp()
        self.ctx.log_path = os.path.join(self.tmp.name, "Player.log")
        self.ctx.log_session = "10:00:00.000"
        self.ctx.slot = 1
        self.ctx.room_seed = "seed"
        self.ctx.tags = self.ctx.tags | {"DeathLink"}
        self.ctx.send_death = mock.AsyncMock()

    def reconnect(self, past, in_run: bool) -> None:
        self.sent.clear()
        self.ctx.send_death.reset_mock()  # only what the reconnect itself sends
        self.parser = LogParser()
        self.parser.in_run, self.parser.runs_started = in_run, sum(isinstance(e, RunStarted) for e in past)
        self.await_(catch_up(self.ctx, self.parser, past))

    def test_run_that_ended_during_the_drop_still_counts(self) -> None:
        self.play(RunStarted("Vanessa", 0), DayReached(1))
        self.ctx.position = {"log": self.ctx.log_session, "events": 2}  # where the live loop had got to
        self.reconnect([RunStarted("Vanessa", 0), DayReached(1), DayReached(2), PvPFought(2, True), DayReached(3),
                        RunEnded(False, 3)], in_run=False)
        self.assertTrue(self.was_sent(day_location("Vanessa", 3)))
        self.assertTrue(self.was_sent("Vanessa - Day 2 PvP Win"))
        self.assertFalse(self.ctx.run["active"])
        self.ctx.send_death.assert_not_called()  # hours late: no DeathLink

    def test_later_runs_count_and_blocks_still_apply(self) -> None:
        self.play(RunStarted("Vanessa", 0), DayReached(1), RunEnded(False, 1))
        self.reconnect([RunStarted("Vanessa", 0), DayReached(1), RunEnded(False, 1),
                        RunStarted("Vanessa", 1), DayReached(1), CardGained(LOCKED.guid, "itm_x", False),
                        DayReached(2), RunEnded(False, 2),
                        RunStarted("Vanessa", 2), DayReached(1)], in_run=True)
        self.assertTrue(self.was_sent(day_location("Vanessa", 1)))
        self.assertFalse(self.was_sent(day_location("Vanessa", 2)))  # held a locked card
        self.assertTrue(self.ctx.run["active"])
        self.assertEqual(self.ctx.run["run_index"], 2)
        self.assertIsNone(self.ctx.blocked_reason())

    def test_first_connection_never_counts_a_run_already_in_the_log(self) -> None:
        """Owner, 2026-10-15: "the archipelago client should NEVER use a past run that was ran before the
        archipelago was launched" (a new seed sent last night's run's Reach Day 1). No concede warning while it
        isn't being played; once it is, it needs conceding, and a new run counts."""
        past = [RunStarted("Vanessa", 0), DayReached(1), DayReached(2), RunEnded(False, 2),
                RunStarted("Vanessa", 1), DayReached(1)]
        self.reconnect(past, in_run=True)
        self.assertFalse(self.was_sent(day_location("Vanessa", 1)))
        self.assertFalse(self.was_sent(day_location("Vanessa", 2)))
        self.assertIsNone(self.ctx.blocked_reason())  # no active run: no warning
        self.play(DayReached(2))  # it's being played
        self.assertIn("BEFORE THIS SEED", self.ctx.blocked_reason())
        self.assertFalse(self.was_sent(day_location("Vanessa", 2)))
        self.play(RunEnded(False, 2), RunStarted("Vanessa", 2), DayReached(1))
        self.assertTrue(self.was_sent(day_location("Vanessa", 1)))
        self.ctx.send_death.assert_not_called()

    def test_a_new_apworld_on_the_same_seed_carries_the_run_on(self) -> None:
        """Owner, 2026-10-15: "the first time connecting to a SEED, not the first time an APWORLD connects" - the
        saved state is the seed's (room seed + slot), so a client restarted on a newer apworld keeps the run."""
        self.play(RunStarted("Vanessa", 0), DayReached(1))
        self.ctx.run, self.ctx.watched, self.ctx.position = {}, {}, {}  # the client closed; a newer one starts
        self.ctx.load_state()
        self.reconnect([RunStarted("Vanessa", 0), DayReached(1), DayReached(2)], in_run=True)
        self.assertTrue(self.was_sent(day_location("Vanessa", 2)))
        self.assertIsNone(self.ctx.blocked_reason())

    def test_a_run_from_before_the_seed_resumed_after_a_game_restart_still_never_counts(self) -> None:
        with open(os.path.join(self.tmp.name, "Player-prev.log"), "w", encoding="utf-8") as f:
            f.write("\n".join(["[10:00:00.000] [Boot] start",
                               "[10:00:00.500] Changing EHero to Vanessa",
                               "[10:00:01.000] [StartRunAppState] Run initialization finalized.",
                               "[10:00:02.000] [AppState] State changed from [ChoiceState] to [PVPCombatState]",
                               "[10:00:03.000] [AppState] State changed from [PVPCombatState] to [ReplayState]",
                               "[10:00:04.000] [AppState] State changed from [ReplayState] to [ChoiceState]"])
                    + "\n")
        self.ctx.log_session = "10:00:00.000"
        self.reconnect([RunStarted("Vanessa", 0), DayReached(1), DayReached(2)], in_run=True)
        self.assertIsNone(self.ctx.blocked_reason())
        self.ctx.log_session = "11:00:00.000"  # the game restarted and resumed it
        self.play(RunStarted("Vanessa", 0))
        self.assertIn("BEFORE THIS SEED", self.ctx.blocked_reason())
        self.play(DayReached(2))
        self.assertFalse(any(self.was_sent(day_location("Vanessa", d)) for d in (1, 2, 3)))

    def test_game_restarted_during_the_drop(self) -> None:
        self.play(RunStarted("Vanessa", 0), DayReached(1))
        with open(os.path.join(self.tmp.name, "Player-prev.log"), "w", encoding="utf-8") as f:
            f.write("\n".join(["[10:00:00.000] [Boot] start",
                               "[10:00:00.500] Changing EHero to Vanessa",
                               "[10:00:01.000] [StartRunAppState] Run initialization finalized.",
                               "[10:00:02.000] [AppState] State changed from [ChoiceState] to [PVPCombatState]",
                               "[10:00:03.000] [AppState] State changed from [PVPCombatState] to [ReplayState]",
                               "[10:00:04.000] [AppState] State changed from [ReplayState] to [ChoiceState]",
                               "[10:00:05.000] [AppState] State changed from [ChoiceState] to [EndRunDefeatState]"])
                    + "\n")
        self.ctx.log_session = "11:00:00.000"
        self.reconnect([RunStarted("Vanessa", 0), DayReached(1), DayReached(2)], in_run=True)
        self.assertTrue(self.was_sent(day_location("Vanessa", 2)))  # from the older log and the new run
        self.assertEqual(self.ctx.run["day"], 2)  # a new run, not the old one resumed
        self.ctx.send_death.assert_not_called()

    def test_missed_run_with_a_locked_hero_still_blocks(self) -> None:
        self.play(RunStarted("Vanessa", 0), DayReached(1), RunEnded(False, 1))
        self.reconnect([RunStarted("Vanessa", 0), DayReached(1), RunEnded(False, 1),
                        RunStarted("Dooley", 1), DayReached(1), DayReached(2), RunEnded(False, 2)], in_run=False)
        self.assertFalse(self.was_sent(day_location("Dooley", 2)))
        self.ctx.send_death.assert_not_called()


class TestReconnectCarriesOn(ClientTestBase):
    """Review 2026-09-30: a reconnect used to judge the whole run again with today's unlocks and alerts. The client
    now carries on from exactly where it stopped (ctx.position)."""

    def setUp(self) -> None:
        super().setUp()
        self.ctx.log_path = os.path.join(self.tmp.name, "Player.log")
        self.ctx.log_session = "10:00:00.000"
        self.ctx.slot = 1
        self.ctx.room_seed = "seed"
        self.ctx.tags = self.ctx.tags | {"DeathLink"}
        self.ctx.send_death = mock.AsyncMock()
        self.log: list = []  # every event of the current game session, as the log holds them

    def live(self, *events) -> None:
        """Events the client sees while watching (as watch_log feeds them)."""
        from ..client import count_event

        async def run():
            for event in events:
                self.log.append(event)
                count_event(self.ctx)
                await dispatch(self.ctx, event)
        self.await_(run())

    def reconnect(self, *unseen) -> None:
        """The connection dropped, the game logged `unseen`, and the client reads the whole log again."""
        self.log.extend(unseen)
        self.sent.clear()
        self.ctx.caught_up = False
        self.parser = LogParser()
        starts = [e for e in self.log if isinstance(e, RunStarted)]
        ends = [i for i, e in enumerate(self.log) if isinstance(e, RunEnded)]
        last_start = max(i for i, e in enumerate(self.log) if isinstance(e, RunStarted)) if starts else -1
        self.parser.in_run = bool(starts) and not any(i > last_start for i in ends)
        self.parser.runs_started = len(starts)
        self.await_(catch_up(self.ctx, self.parser, list(self.log)))
        self.ctx.caught_up = True
        self.ctx.receive_traps()

    def bypass(self) -> None:
        self.ctx.items_received.append(NetworkItem(item_name_to_id["Lock Bypass"], 0, 0, 0))

    def test_a_bypass_never_unblocks_the_days_before_it(self) -> None:
        self.bypass()
        self.live(RunStarted("Vanessa", 0), DayReached(1), CardGained(LOCKED.guid, "itm_x", True), DayReached(2),
                  DayReached(3))
        self.ctx.use_bypass(LOCKED.guid)
        self.live(DayReached(4))
        self.reconnect(DayReached(5))
        self.assertFalse(self.was_sent(day_location("Vanessa", 2)))
        self.assertFalse(self.was_sent(day_location("Vanessa", 3)))
        self.assertTrue(self.was_sent(day_location("Vanessa", 5)))

    def test_unblock_by_hand_survives_a_reconnect(self) -> None:
        self.live(RunStarted("Vanessa", 0), DayReached(1), CardGained(LOCKED.guid, "itm_x", True))
        self.ctx.clear_blocks()
        self.reconnect(DayReached(2))
        self.assertIsNone(self.ctx.blocked_reason())
        self.assertTrue(self.was_sent(day_location("Vanessa", 2)))

    def test_no_old_alerts_again(self) -> None:
        self.live(RunStarted("Vanessa", 0), DayReached(1), CardGained(LOCKED.guid, "itm_x", True), CardSold("itm_x"))
        self.ctx.overlay = mock.Mock()
        self.reconnect()
        toasts = [c.args[0] for c in self.ctx.overlay.toast.call_args_list]
        self.assertFalse([t for t in toasts if "SELL" in t or "NOT SENT" in t])

    def test_game_restart_then_reconnect_keeps_the_run(self) -> None:
        self.live(RunStarted("Vanessa", 0), *[DayReached(d) for d in range(1, 7)])
        with open(os.path.join(self.tmp.name, "Player-prev.log"), "w", encoding="utf-8") as f:
            f.write("[10:00:00.000] [Boot] start\n[10:00:01.000] [StartRunAppState] Run initialization finalized.\n")
        self.ctx.log_session, self.log = "11:00:00.000", []  # the game restarted: a new log
        self.live(RunStarted("Vanessa", 0), DayReached(1))  # the run resumed: log day 1 = its real day 6
        self.ctx.on_deathlink({"time": 1.0, "source": "Friend", "cause": "Friend fell."})
        self.reconnect(DayReached(2), PvPFought(2, True))
        self.assertTrue(self.ctx.run["deathlink_owed"])
        self.assertEqual(self.ctx.run["day"], 7)
        self.assertFalse(self.was_sent("Vanessa - Day 2 PvP Win"))

    def test_trap_received_during_a_drop_uses_todays_day(self) -> None:
        item = next(c for c in CARDS if c.shop and c.hero == "Common" and c.guid != LOCKED.guid)
        self.live(RunStarted("Vanessa", 0), DayReached(1), CardGained(item.guid, "itm_a", True))
        self.ctx.caught_up = False  # dropped: the trap arrives with the reconnect, before the log is read
        self.ctx.items_received.append(NetworkItem(item_name_to_id["Sell Trap"], 0, 0, 0))
        self.ctx.receive_traps()
        self.reconnect(*[DayReached(d) for d in range(2, 9)])
        self.see_board()  # lands on memory's first read
        self.assertEqual(self.ctx.run["traps"][0]["deadline"], 10)  # day 8 + 2
        self.assertTrue(self.was_sent(day_location("Vanessa", 8)))

    def test_run_started_during_a_drop_with_a_locked_card_is_conceded_without_a_deathlink(self) -> None:
        """User, 2026-09-30: "2 a, however dont count that as a deathlink"."""
        self.ctx.slot_data["death_link_on_concede"] = True
        self.live(RunStarted("Vanessa", 0), DayReached(1), RunEnded(False, 1))
        self.reconnect(RunStarted("Vanessa", 1), DayReached(1), CardGained(LOCKED.guid, "itm_x", True))
        self.ctx.send_death.reset_mock()  # run 0 was lost while watched: its DeathLink was right
        self.assertIn("CONCEDE", self.ctx.blocked_reason())
        self.live(CardSold("itm_x"), DayReached(2))
        self.assertFalse(self.was_sent(day_location("Vanessa", 2)))  # selling doesn't fix it
        self.live(RunEnded(False, 2, conceded=True))
        self.ctx.send_death.assert_not_called()


class TestUnknownHeroUnblock(ClientTestBase):
    def test_unblock_never_counts_a_hero_outside_the_seed(self) -> None:
        """Review 2026-09-30: this crashed the client (unknown check name) and kept crashing on every re-read."""
        self.play(RunStarted("Mak", 0))
        self.ctx.clear_blocks()
        self.play(DayReached(2), RunEnded(True, 10))
        self.assertEqual(self.sent, set())


class TestCommandsTakeTextAsTyped(ClientTestBase):
    def test_locked_with_a_two_word_hero(self) -> None:
        from ..client import BazaarCommandProcessor
        out = []
        commands = BazaarCommandProcessor(self.ctx)
        commands.output = out.append
        commands("/locked The Dragons")
        self.assertTrue(out)

    def test_logpath_keeps_backslashes_and_spaces_and_checks_the_file(self) -> None:
        from ..client import BazaarCommandProcessor
        folder = os.path.join(self.tmp.name, "Tempo Storm", "The Bazaar")
        os.makedirs(folder)
        path = os.path.join(folder, "Player.log")
        open(path, "w").close()
        commands = BazaarCommandProcessor(self.ctx)
        commands.output = lambda text: None
        before = self.ctx.log_path
        commands(r"/logpath C:\no\such folder\Player.log")
        self.assertEqual(self.ctx.log_path, before)
        commands(f"/logpath {path}")
        self.assertEqual(self.ctx.log_path, path)


class TestShopPadlocks(ClientTestBase):
    """With the memory reader on, only the locked cards actually on offer are named and padlocked - by which card
    (its instance id); where it is on screen is the overlay's, from memory (padlocks.py)."""

    def setUp(self) -> None:
        super().setUp()
        from ..client import MERCHANT_DATA, SHOP_CARDS
        from ..merchants import possible_stock
        self.merchant = next(guid for guid, m in MERCHANT_DATA.items()
                             if LOCKED in possible_stock(m["stock"], "Vanessa", SHOP_CARDS))
        free = [c for c in SHOP_CARDS if c.hero == "Vanessa" and c.guid != LOCKED.guid][:2]
        self.row = [free[0], LOCKED, free[1]]
        self.ctx.overlay = mock.Mock()
        self.play(RunStarted("Vanessa"), DayReached(1))

    def snapshot(self, cards, encounter=None, state="Encounter"):
        from ..memreader import Offer, Snapshot
        return Snapshot(state, encounter or self.merchant,
                        tuple(Offer(f"itm_{c.guid}", c.guid, "Item") for c in cards))

    def enter(self) -> None:
        from ..logparser import EncounterEntered
        self.play(EncounterEntered(self.merchant))

    def padlocks(self):
        """The last show_padlocks call as (the padlocked cards, waits for the reveal)."""
        call = self.ctx.overlay.show_padlocks.call_args
        return [lock.card for lock in call.args[0]], call.kwargs.get("reveal", False)

    def test_only_the_locked_card_on_offer_is_named_and_padlocked(self) -> None:
        self.ctx.handle_snapshot(self.snapshot(self.row))
        self.enter()
        self.assertEqual(self.padlocks(), ([f"itm_{LOCKED.guid}"], True))
        self.assertEqual(self.ctx.overlay.show_padlocks.call_args.args[0][0].place, 1)  # turns face-up second

    def test_buying_it_takes_the_padlock_away(self) -> None:
        self.ctx.handle_snapshot(self.snapshot(self.row))
        self.enter()
        self.ctx.handle_snapshot(self.snapshot([self.row[0], self.row[2]]))
        self.assertEqual(self.padlocks(), ([], False))

    def test_buying_another_card_keeps_the_padlock_and_waits_for_no_reveal(self) -> None:
        self.ctx.handle_snapshot(self.snapshot(self.row))
        self.ctx.handle_snapshot(self.snapshot([LOCKED, self.row[2]]))  # bought the leftmost
        self.assertEqual(self.padlocks(), ([f"itm_{LOCKED.guid}"], False))

    def test_back_in_the_shop_after_a_level_up_is_no_new_row(self) -> None:
        """Seen 2026-10-01: a purchase levelled the player up, then the shop came back."""
        self.ctx.handle_snapshot(self.snapshot(self.row))
        self.ctx.handle_snapshot(self.snapshot([LOCKED, self.row[2]]))  # bought the leftmost
        self.ctx.handle_snapshot(self.snapshot([], encounter=None, state="LevelUp"))
        self.ctx.handle_snapshot(self.snapshot([LOCKED, self.row[2]]))
        self.assertEqual(self.padlocks(), ([f"itm_{LOCKED.guid}"], False))

    def test_a_reroll_is_a_new_row(self) -> None:
        other = [c for c in self.row if c is not LOCKED]
        self.ctx.handle_snapshot(self.snapshot(self.row))
        rerolled = self.snapshot([LOCKED] + other)
        rerolled = rerolled._replace(offers=tuple(o._replace(instance=o.instance + "_new") for o in rerolled.offers))
        self.ctx.handle_snapshot(rerolled)
        self.assertEqual(self.padlocks(), ([f"itm_{LOCKED.guid}_new"], True))

    def test_an_unlock_arriving_in_the_shop_takes_its_padlock_away(self) -> None:
        self.ctx.handle_snapshot(self.snapshot(self.row))
        self.enter()
        unlock = NetworkItem(BASE_ID + LOCKED.ap_id, 0, 0, 0)
        self.ctx.items_received.append(unlock)
        self.ctx.on_package("ReceivedItems", {"index": 1, "items": [unlock]})
        self.assertEqual(self.padlocks(), ([], False))

    def test_a_level_up_is_padlocked_too_though_the_log_never_mentions_it(self) -> None:
        self.ctx.handle_snapshot(self.snapshot(self.row, encounter=None, state="LevelUp"))
        self.assertEqual(self.padlocks(), ([f"itm_{LOCKED.guid}"], True))

    def test_without_memory_nothing_is_padlocked(self) -> None:
        self.enter()
        self.assertFalse(self.ctx.overlay.show_padlocks.called and self.padlocks()[0])

    def test_a_torn_read_keeps_the_padlocks_and_a_lasting_one_clears_them(self) -> None:
        """2026-11-12 (owner's other PC: padlocks "go away for a bit"): one shop read caught mid-change came back as
        no screen and wiped every padlock until the next read. It's held NO_SCREEN_HOLD; one that lasts still clears."""
        from ..client import NO_SCREEN_HOLD
        from ..memreader import Snapshot
        self.ctx.handle_snapshot(self.snapshot(self.row))
        calls = self.ctx.overlay.show_padlocks.call_count
        with mock.patch("time.monotonic", return_value=1000.0):
            self.ctx.handle_snapshot(Snapshot(None, None, ()))
        self.assertEqual(self.ctx.overlay.show_padlocks.call_count, calls)  # untouched
        with mock.patch("time.monotonic", return_value=1000.0 + NO_SCREEN_HOLD / 2):
            self.ctx.handle_snapshot(self.snapshot(self.row))  # back: the same row, no new reveal
        self.assertEqual(self.padlocks(), ([f"itm_{LOCKED.guid}"], False))
        with mock.patch("time.monotonic", return_value=2000.0):
            self.ctx.handle_snapshot(Snapshot(None, None, ()))
        with mock.patch("time.monotonic", return_value=2000.0 + NO_SCREEN_HOLD + 0.1):
            self.ctx.handle_snapshot(Snapshot(None, None, ()))  # it lasted: a real screen change
        self.assertEqual(self.padlocks(), ([], False))

    def test_no_other_refresh_clears_them_during_a_torn_read_either(self) -> None:
        """Review 2026-11-12: a log line or a stash flip during a "no screen" read refreshed the padlocks too."""
        from ..memreader import Snapshot
        self.ctx.handle_snapshot(self.snapshot(self.row))
        calls = self.ctx.overlay.show_padlocks.call_count
        with mock.patch("time.monotonic", return_value=1000.0):
            self.ctx.handle_snapshot(Snapshot(None, None, ()))
            self.ctx.refresh_padlocks()  # e.g. a log line handled now
        self.assertEqual(self.ctx.overlay.show_padlocks.call_count, calls)

    def test_offers_are_read_at_once_when_cards_are_dealt_or_flip_or_one_is_unknown(self) -> None:
        """2026-11-12: padlocks came up to a second late when the offers were read after the flip."""
        from ..client import offers_due
        from ..memreader import BoardUI, Offer
        still, dealing, flipping = (BoardUI(False, False, False, False, revealing=r, dealing=d)
                                    for r, d in ((False, False), (False, True), (True, False)))
        known = self.snapshot(self.row)
        self.assertTrue(offers_due(still, dealing, known))
        self.assertTrue(offers_due(still, flipping, known))
        self.assertFalse(offers_due(flipping, flipping, known))  # only as it starts
        self.assertFalse(offers_due(still, still, known))
        self.assertTrue(offers_due(still, still, known._replace(offers=(Offer("itm_new", None, None),))))

    def test_screens_that_offer_no_row_of_items_get_none(self) -> None:
        self.ctx.handle_snapshot(self.snapshot(self.row))
        self.ctx.handle_snapshot(self.snapshot(self.row, state="Pedestal"))
        self.assertEqual(self.padlocks(), ([], False))

    def yours(self):
        """The last show_board_padlocks call: the padlocked cards of your board and stash."""
        return [lock.card for lock in self.ctx.overlay.show_board_padlocks.call_args.args[0]]

    def test_your_stash_and_the_shop_are_both_padlocked_whether_it_is_open_or_not(self) -> None:
        """Owner, 2026-10-15: a padlock shows exactly while its card can be seen - the stash flips over the shop,
        so which of them faces you is memory's (unity.faces_camera), never the open flag."""
        from ..memreader import BoardUI
        free = self.row[0]
        self.play(CardGained(LOCKED.guid, "itm_a", False))  # yours, locked: it blocks checks until sold
        snapshot = self.snapshot(self.row)._replace(stash=((5, LOCKED.guid, "itm_a"), (0, free.guid, "itm_b")))
        self.ctx.handle_snapshot(snapshot)
        for opened in (True, False):
            self.ctx.handle_board_ui(BoardUI(False, False, opened, False, False))
            self.assertEqual(self.yours(), ["itm_a"])
            self.assertEqual(self.padlocks()[0], [f"itm_{LOCKED.guid}"])

    def test_a_right_clicked_monsters_locked_item_gets_a_padlock_and_loses_it_when_the_view_closes(self) -> None:
        """Owner, 2026-10-15: padlocks on a monster's board when right-clicking it on the fight-choice screen."""
        from ..memreader import BoardUI
        self.ctx.handle_snapshot(self.snapshot(self.row, state="Choice"))
        board = (("monster:0", LOCKED.guid), ("monster:1", self.row[0].guid))
        self.ctx.handle_board_ui(BoardUI(True, False, False, False, False, inspecting=True, monster_items=board))
        self.assertEqual(self.yours(), ["monster:0"])
        self.ctx.handle_board_ui(BoardUI(False, False, False, False, False))
        self.assertEqual(self.yours(), [])

    def test_a_transformed_card_in_the_stash_gets_no_padlock(self) -> None:
        """Owner, 2026-10-01: "Lets allow transformations" - what a card turns into is allowed, locked or not."""
        from ..logparser import CardTransformed
        self.play(CardTransformed("itm_old", "itm_b"))
        self.ctx.handle_snapshot(self.snapshot(self.row)._replace(stash=((0, LOCKED.guid, "itm_b"),)))
        self.assertEqual(self.yours(), [])

    def test_a_card_the_data_doesnt_know_never_stops_the_others_padlocks(self) -> None:
        """No sizes are needed any more (positions come from memory), so one unknown card costs nothing."""
        self.play(CardGained(LOCKED.guid, "itm_b", False))
        self.ctx.handle_snapshot(self.snapshot(self.row)._replace(
            stash=((0, "not-a-known-card", "itm_a"), (5, LOCKED.guid, "itm_b"))))
        self.assertEqual(self.yours(), ["itm_b"])

    def test_your_boards_locked_cards_get_padlocks_in_pvp_too(self) -> None:
        """Owner, 2026-10-14: "I would like the padlocks to show on items on the board"; 2026-11-09: only the PvP
        opponent's side has none ("In every other scenario they are visible")."""
        board = ((2, LOCKED.guid, "itm_mine"), (4, self.row[0].guid, "itm_free"))
        self.play(CardGained(LOCKED.guid, "itm_mine", False))
        self.ctx.handle_snapshot(self.snapshot(self.row)._replace(board=board))
        self.assertEqual([lock.card for lock in self.ctx.overlay.show_board_padlocks.call_args.args[0]], ["itm_mine"])
        self.ctx.handle_snapshot(self.snapshot([], state="PVPCombat")._replace(board=board))
        self.assertEqual([lock.card for lock in self.ctx.overlay.show_board_padlocks.call_args.args[0]], ["itm_mine"])

    def test_a_monster_fight_padlocks_the_monsters_locked_items_and_your_board(self) -> None:
        """Owner, 2026-11-09: "During the fight show the padlocks ... treat it in every scenario (Unless its a pvp
        fight) that the items have padlocks on them"."""
        from ..memreader import BoardUI
        board = ((2, LOCKED.guid, "itm_mine"),)
        self.play(CardGained(LOCKED.guid, "itm_mine", False))
        self.ctx.handle_snapshot(self.snapshot([], state="Combat")._replace(board=board))
        fight = (("itm_theirs", LOCKED.guid), ("itm_free", self.row[0].guid))
        self.ctx.handle_board_ui(BoardUI(False, False, False, False, False, monster_items=fight))
        self.assertEqual(sorted(self.yours()), ["itm_mine", "itm_theirs"])

    def test_of_two_copies_only_the_one_to_sell_has_a_padlock(self) -> None:
        """Owner 2026-11-16: "I get a duplicate of an item that is locked but the original is unlocked for the run
        or vice versa due to a special case... I wouldn't know which one I would need to sell so a padlock on it
        would be nice" - the padlock sits exactly on the copies that block checks."""
        from ..logparser import CardTransformed
        self.play(CardTransformed("itm_old", "itm_made"))  # a copy made by a transform: allowed
        self.play(CardGained(LOCKED.guid, "itm_bought", False))  # a copy you took: blocks checks
        stash = ((0, LOCKED.guid, "itm_made"), (3, LOCKED.guid, "itm_bought"))
        self.ctx.handle_snapshot(self.snapshot(self.row)._replace(stash=stash))
        self.assertEqual(self.yours(), ["itm_bought"])
        self.play(CardSold("itm_bought"))
        self.ctx.handle_snapshot(self.snapshot(self.row)._replace(stash=stash[:1]))
        self.assertEqual(self.yours(), [])  # sold: the one left is fine to keep

    def test_a_free_card_bought_at_a_locked_merchant_has_the_padlock_its_twin_from_elsewhere_not(self) -> None:
        """The "vice versa" case: the card isn't locked, but a copy taken at a locked merchant blocks checks."""
        from ..logparser import EncounterEntered, EncounterLeft
        from ..items import ENCOUNTER_UNLOCKS
        free = self.row[0]
        self.ctx.slot_data["encounter_locks"] = [i for i, guids in ENCOUNTER_UNLOCKS.items() if self.merchant in guids]
        self.assertTrue(self.ctx.slot_data["encounter_locks"])
        self.play(CardGained(free.guid, "itm_elsewhere", True))  # bought at an open shop: yours to keep
        self.play(EncounterEntered(self.merchant), CardGained(free.guid, "itm_there", True), EncounterLeft())
        stash = ((0, free.guid, "itm_elsewhere"), (3, free.guid, "itm_there"))
        self.ctx.handle_snapshot(self.snapshot([])._replace(stash=stash))
        self.assertEqual(self.yours(), ["itm_there"])

    def test_a_sell_traps_card_has_the_burning_skull_not_a_padlock(self) -> None:
        """Owner 2026-11-16: "The sell trap icon instead of padlock shoud be the skull with flames"."""
        free = self.row[0]
        self.play(CardGained(LOCKED.guid, "itm_held", False))
        self.ctx.run["traps"] = [{"instance": "itm_trapped", "guid": free.guid, "deadline": 3}]
        stash = ((0, LOCKED.guid, "itm_held"), (2, free.guid, "itm_trapped"), (4, free.guid, "itm_twin"))
        self.ctx.handle_snapshot(self.snapshot(self.row)._replace(stash=stash))
        locks = self.ctx.overlay.show_board_padlocks.call_args.args[0]
        self.assertEqual({(lock.card, lock.kind) for lock in locks}, {("itm_held", "lock"), ("itm_trapped", "sell_trap")})


class TestTransforms(ClientTestBase):
    """Owner, 2026-10-01: "Lets allow transformations"."""

    def test_a_held_locked_card_that_transforms_stops_blocking_checks(self) -> None:
        from ..logparser import CardTransformed
        self.play(RunStarted("Vanessa"), DayReached(1), CardGained(LOCKED.guid, "itm_x", False))
        self.assertIn("UNTIL", self.ctx.blocked_reason())
        self.play(CardTransformed("itm_x", "itm_y"), DayReached(2))
        self.assertIsNone(self.ctx.blocked_reason())
        self.assertTrue(self.was_sent(day_location("Vanessa", 2)))
        self.assertIn("itm_y", self.ctx.run["transformed"])


def _encounter(merchant: bool):
    """A lockable merchant, or a plain event (one that hands out no items), from the data - below Diamond, so
    Event Rarity Progression doesn't lock it as well."""
    from ..data import ENCOUNTERS, EVENTS, MERCHANT_DATA, OFFER_DATA
    return next(e for e in ENCOUNTERS if e.merchant == merchant
                and all(EVENTS[g]["tier"] in ("Bronze", "Silver", "Gold") for g in e.guids)
                and (merchant or not any(g in OFFER_DATA or g in MERCHANT_DATA for g in e.guids)))


def _event(tier: str, **flags):
    """An event template of this rarity (level_up / expedition flags as given, False otherwise), no merchant."""
    from ..data import EVENTS, MERCHANT_DATA, OFFER_DATA
    want = {"level_up": False, "expedition": False, **flags}
    return next(g for g, e in EVENTS.items() if e["tier"] == tier and g not in MERCHANT_DATA and g not in OFFER_DATA
                and all(e[k] == v for k, v in want.items()))


class TestEncounterLocks(ClientTestBase):
    """Merchant and event locks, enforced by the client (owner's rulings in docs/ENCOUNTER-LOCKS.md)."""

    def setUp(self) -> None:
        super().setUp()
        from ..items import encounter_item
        self.event_lock, self.shop_lock = _encounter(False), _encounter(True)
        self.event_id = item_name_to_id[encounter_item(self.event_lock)]
        self.shop_id = item_name_to_id[encounter_item(self.shop_lock)]
        self.ctx.slot_data.update(encounter_locks=[self.event_id, self.shop_id], event_rarity=3,
                                  exempt_expeditions=True)

    def receive(self, item_id: int) -> None:
        self.ctx.items_received.append(NetworkItem(item_id, 0, 0, 0))
        self.ctx.on_package("ReceivedItems", {"index": 1, "items": [NetworkItem(item_id, 0, 0, 0)]})

    def test_a_locked_event_blocks_checks_for_the_rest_of_the_run(self) -> None:
        from ..logparser import EncounterEntered
        self.play(RunStarted("Vanessa"), DayReached(1), EncounterEntered(self.event_lock.guids[0]), DayReached(2))
        self.assertIn("LOCKED", self.ctx.blocked_reason())
        self.assertFalse(self.was_sent(day_location("Vanessa", 2)))
        self.receive(self.event_id)  # its unlock arrives: the block goes
        self.assertIsNone(self.ctx.blocked_reason())

    def test_a_bypass_lets_a_locked_event_through(self) -> None:
        from ..items import LOCK_BYPASS_ID
        from ..logparser import EncounterEntered
        guid = self.event_lock.guids[0]
        self.play(RunStarted("Vanessa"), DayReached(1), EncounterEntered(guid))
        self.receive(LOCK_BYPASS_ID)
        self.ctx.use_bypass(guid)
        self.assertIsNone(self.ctx.blocked_reason())
        self.assertEqual(self.ctx.bypasses_ready(), 0)
        self.play(EncounterEntered(guid), DayReached(2))  # allowed for the rest of the run
        self.assertTrue(self.was_sent(day_location("Vanessa", 2)))

    def test_a_bypass_button_under_a_locked_events_padlock_before_going_in(self) -> None:
        """Owner 2026-11-30: "Allow bypasses to be used on events, before you even click on the event"; the button
        right under the padlock, only while a bypass is ready."""
        from unittest import mock
        from ..items import LOCK_BYPASS_ID
        from ..logparser import EncounterEntered
        from ..memreader import Offer, Snapshot
        self.ctx.overlay = mock.Mock()
        guid, free = self.event_lock.guids[0], _event("Bronze")
        screen = Snapshot("Choice", None, (Offer("enc_0", guid, "EventEncounter"), Offer("enc_1", free, "EventEncounter")))
        self.play(RunStarted("Vanessa"), DayReached(1))
        self.ctx.handle_snapshot(screen)
        shown = lambda: self.ctx.overlay.show_padlocks.call_args.args[0]
        self.assertEqual([lock.kind for lock in shown() if lock.card == "enc_0"], ["lock"])  # no bypass: no button
        self.receive(LOCK_BYPASS_ID)
        self.ctx.refresh_padlocks()
        buttons = [lock for lock in shown() if lock.kind == "bypass"]
        self.assertEqual([(b.card, b.bypass) for b in buttons], [("enc_0", guid)])
        self.ctx.use_bypass(guid)  # the button, before going in
        self.assertEqual(self.ctx.bypasses_ready(), 0)
        self.assertFalse([lock for lock in shown() if lock.card == "enc_0"])  # padlock and button gone
        self.play(EncounterEntered(guid), DayReached(2))
        self.assertIsNone(self.ctx.blocked_reason())
        self.assertTrue(self.was_sent(day_location("Vanessa", 2)))

    def test_a_locked_merchant_only_blocks_what_you_take_there(self) -> None:
        from ..logparser import EncounterEntered, EncounterLeft
        unlocked = next(c for c in CARDS if c.shop and c.hero == "Common")
        guid = self.shop_lock.guids[0]
        self.play(RunStarted("Vanessa"), DayReached(1), EncounterEntered(guid))
        self.assertIsNone(self.ctx.blocked_reason())  # visiting is fine
        self.play(CardGained(unlocked.guid, "itm_s", True))
        self.assertIn("UNTIL", self.ctx.blocked_reason())
        self.play(CardSold("itm_s"), EncounterLeft())
        self.assertIsNone(self.ctx.blocked_reason())
        self.play(EncounterEntered(guid), CardGained(unlocked.guid, "itm_t", True))
        self.receive(self.shop_id)  # the merchant's unlock arrives: you can keep it
        self.assertIsNone(self.ctx.blocked_reason())

    def test_rarity_stages_and_the_extra_copy(self) -> None:
        from ..items import EVENT_RARITY_ID
        diamond, legendary = _event("Diamond"), _event("Legendary")
        self.assertTrue({diamond, legendary} <= self.ctx.locked_event_guids())
        self.receive(EVENT_RARITY_ID)
        self.assertNotIn(diamond, self.ctx.locked_event_guids())
        self.assertIn(legendary, self.ctx.locked_event_guids())
        self.receive(EVENT_RARITY_ID)
        self.assertNotIn(legendary, self.ctx.locked_event_guids())
        self.assertEqual(self.ctx.bypasses_ready(), 0)
        self.receive(EVENT_RARITY_ID)  # past the two stages: a Lock Bypass
        self.assertEqual(self.ctx.bypasses_ready(), 1)

    def test_level_ups_and_exempt_expeditions_are_never_rarity_locked(self) -> None:
        expedition = _event("Legendary", expedition=True)
        self.assertNotIn(_event("Diamond", level_up=True), self.ctx.locked_event_guids())
        self.assertNotIn(expedition, self.ctx.locked_event_guids())
        self.ctx.slot_data["exempt_expeditions"] = False
        self.assertIn(expedition, self.ctx.locked_event_guids())

    def test_no_rarity_lock_without_the_item_in_the_seed(self) -> None:
        self.ctx.slot_data["event_rarity"] = 0
        self.assertNotIn(_event("Diamond"), self.ctx.locked_event_guids())


class TestAllLockedChoice(ClientTestBase):
    """Every event offered is locked: the least rare is let through, the same one every time (owner, 2026-10-01)."""

    def setUp(self) -> None:
        super().setUp()
        self.ctx.slot_data.update(encounter_locks=[], event_rarity=2, exempt_expeditions=True)
        from ..data import EVENTS
        diamonds = [g for g, e in EVENTS.items() if e["tier"] == "Diamond" and not e["level_up"] and not e["expedition"]]
        self.a, self.b = diamonds[0], diamonds[1]
        self.legendary = _event("Legendary")

    def screen(self, *offers):
        from ..memreader import Offer, Snapshot
        return Snapshot("Choice", None, tuple(Offer(f"enc_{i}", t, k) for i, (t, k) in enumerate(offers)))

    def test_least_rare_is_let_through_and_entering_it_is_fine(self) -> None:
        from ..logparser import EncounterEntered
        self.play(RunStarted("Vanessa"), DayReached(1))
        self.ctx.handle_snapshot(self.screen((self.legendary, "EventEncounter"), (self.a, "EventEncounter")))
        self.assertEqual(self.ctx.run["let_through"], [self.a])
        self.play(EncounterEntered(self.a), DayReached(2))
        self.assertIsNone(self.ctx.blocked_reason())

    def test_offers_read_before_the_screen_turned_into_the_choice_still_let_one_through(self) -> None:
        """A friend's v0.9.0 game (2026-10-06): three locked events padlocked, none let through. The check only ran
        when the offers changed; memory can have them a reading before the screen reads as the choice."""
        from ..memreader import Snapshot
        self.play(RunStarted("Vanessa"), DayReached(1))
        early = self.screen((self.legendary, "EventEncounter"), (self.a, "EventEncounter"))
        self.ctx.handle_snapshot(Snapshot("Loot", None, early.offers))
        self.ctx.handle_snapshot(early)
        self.assertEqual(self.ctx.run.get("let_through"), [self.a])

    def test_a_choice_seen_before_the_log_starts_the_run_still_lets_one_through(self) -> None:
        self.ctx.handle_snapshot(self.screen((self.legendary, "EventEncounter"), (self.a, "EventEncounter")))
        self.play(RunStarted("Vanessa"), DayReached(1))
        self.assertEqual(self.ctx.run.get("let_through"), [self.a])

    def test_a_tie_picks_the_same_one_every_time(self) -> None:
        from ..encounters import let_through
        snapshot = self.screen((self.a, "EventEncounter"), (self.b, "EventEncounter"))
        locked = self.ctx.locked_event_guids()
        picks = {let_through(snapshot.offers, locked) for _ in range(20)}
        self.assertEqual(len(picks), 1)
        self.assertIn(picks.pop(), (self.a, self.b))

    def test_not_when_an_allowed_option_is_on_screen(self) -> None:
        from ..encounters import let_through
        bubble = next(c.guid for c in CARDS if c.shop)
        snapshot = self.screen((self.a, "EventEncounter"), (bubble, "Item"))
        self.assertIsNone(let_through(snapshot.offers, self.ctx.locked_event_guids()))


class TestEventPadlocks(ClientTestBase):
    """A padlock on each locked merchant/event on a choice screen, on its option from memory
    (docs/ENCOUNTER-LOCKS.md)."""

    def setUp(self) -> None:
        super().setUp()
        self.ctx.slot_data.update(encounter_locks=[], event_rarity=2, exempt_expeditions=True)
        self.ctx.overlay = mock.Mock()
        self.play(RunStarted("Vanessa"), DayReached(1))
        self.locked, self.free = _event("Diamond"), _event("Bronze")

    def screen(self, state, *offers):
        from ..memreader import Offer, Snapshot
        return Snapshot(state, None, tuple(Offer(f"enc_{i}", t, k) for i, (t, k) in enumerate(offers)))

    def padlocks(self):
        """The last show_padlocks call: the padlocked options' places in the row (AP markers aren't padlocks)."""
        return [lock.place for lock in self.ctx.overlay.show_padlocks.call_args.args[0] if not lock.marker]

    def markers(self):
        """The last show_padlocks call's AP markers: (place in the row, colour)."""
        return [(lock.place, lock.marker) for lock in self.ctx.overlay.show_padlocks.call_args.args[0] if lock.marker]

    def test_hourly_choice(self) -> None:
        self.ctx.handle_snapshot(self.screen("Choice", (self.free, "EventEncounter"), (self.locked, "EventEncounter"),
                                             (self.free, "EventEncounter")))
        self.assertEqual(self.padlocks(), [1])

    def test_ticket_day_has_four(self) -> None:
        self.ctx.handle_snapshot(self.screen("Choice", *[(self.free, "EventEncounter")] * 3,
                                             (self.locked, "EventEncounter")))
        self.assertEqual(self.padlocks(), [3])

    def test_a_line_with_the_portal_bubble(self) -> None:
        bubble = next(c.guid for c in CARDS if c.shop)
        self.ctx.handle_snapshot(self.screen("Encounter", (bubble, "Item"), (self.free, "EventEncounter"),
                                             (self.locked, "EventEncounter")))
        self.assertEqual(self.padlocks(), [2])

    def test_a_line_without_the_bubble(self) -> None:
        self.ctx.handle_snapshot(self.screen("Encounter", (self.free, "EventEncounter"),
                                             (self.locked, "EventEncounter")))
        self.assertEqual(self.padlocks(), [1])

    def test_monsters_get_none_and_an_unmeasured_count_still_gets_its_padlocks(self) -> None:
        """Owner, 2026-10-15: event padlocks come from memory now, so a count never measured isn't left bare."""
        self.ctx.handle_snapshot(self.screen("Choice", (BRONZE_MONSTER, "CombatEncounter")))
        self.assertEqual(self.padlocks(), [])
        self.ctx.handle_snapshot(self.screen("Choice", (self.free, "EventEncounter"),
                                             (self.locked, "EventEncounter")))
        self.assertEqual(self.padlocks(), [1])


class TestCheckMarkers(TestEventPadlocks):
    """Owner, 2026-11-13: "the archipelago logo on top of a colored square whenever an event shows up with an
    incomplete check, green = in logic, yellow = out of logic. NO GREY" - on monster and PvP cards ("Monsters + PvP
    fight"), top-right corner."""

    def setUp(self) -> None:
        super().setUp()
        self.ctx.slot_data.update(monster_tiers={str(d): ["Bronze", "Legendary"] for d in range(1, 16)},
                                  pvp_win_checks=True, logic={"day_10": 0, "last_day": 0, "diamond": 0, "legendary": 0},
                                  lock_items=[item_name_to_id["Legendary Items"]])

    def monster(self, tier: str) -> str:
        from ..data import MONSTERS
        return next(g for g, m in MONSTERS.items() if m["tier"] == tier)

    def test_a_monster_with_a_check_to_get(self) -> None:
        from ..memreader import Snapshot, Offer
        row = Snapshot("Choice", None, (Offer("m0", self.monster("Bronze"), "CombatEncounter"),
                                        Offer("e1", self.locked, "EventEncounter"),
                                        Offer("m2", self.monster("Legendary"), "CombatEncounter")), day=1)
        self.ctx.handle_snapshot(row)
        # Bronze: day 1's Bronze check, in logic; Legendary: also day 1's Legendary one, which needs Legendary Items
        self.assertEqual(self.markers(), [(0, "green"), (2, "green")])  # one in-logic check is enough for green
        self.assertEqual(self.padlocks(), [1])  # the locked event keeps its padlock
        self.ctx.stored_data[self.ctx.sent_key()] = [location_name_to_id[monster_location("Vanessa", 1, "Bronze")]]
        self.ctx.handle_snapshot(row._replace(offers=row.offers[1:]))
        self.assertEqual(self.markers(), [(1, "yellow")])  # only the Legendary check is left: out of logic
        self.ctx.stored_data[self.ctx.sent_key()] += [location_name_to_id[monster_location("Vanessa", 1, "Legendary")]]
        self.ctx.handle_snapshot(row)
        self.assertEqual(self.markers(), [])  # NO GREY: nothing for checks already done

    def test_the_pvp_card(self) -> None:
        from ..memreader import Snapshot, Offer
        pvp = Snapshot("Choice", None, (Offer("pvp_1", "b79845a7-f806-4e7a-9011-d98ebd22a323", "PvpEncounter"),),
                       day=3, victories=2)
        self.ctx.handle_snapshot(pvp)
        self.assertEqual(self.markers(), [(0, "green")])  # day 3's PvP-win check
        self.ctx.stored_data[self.ctx.sent_key()] = [location_name_to_id[pvp_location("Vanessa", 3)]]
        self.ctx.refresh_padlocks()  # (the same reading again is skipped as unchanged)
        self.assertEqual(self.markers(), [])
        self.ctx.memory = pvp._replace(victories=9)  # the 10th win would get the 10-wins check
        self.ctx.refresh_padlocks()
        self.assertEqual(self.markers(), [(0, "green")])


class TestUnlocksInLogicCount(ClientTestBase):
    """The menu/tracker "in logic" count follows the world's unlock rules (locations.item_requirements, 2026-10-06)."""

    def test_legendary_monsters_and_late_pvp_wait_for_their_unlocks(self) -> None:
        legendary_id = item_name_to_id["Legendary Items"]
        self.ctx.slot_data.update({"logic": {"day_10": 0, "last_day": 0, "diamond": 0, "legendary": 0}, "event_rarity": 2,
                                   "lock_items": [legendary_id],
                                   "monster_tiers": {str(d): ["Bronze", "Legendary"] for d in range(1, 16)}})

        def in_logic() -> set:
            return {check.name for check, _, ok in self.ctx.check_states("Vanessa") if ok}
        before = in_logic()
        self.assertIn(pvp_location("Vanessa", 7), before)
        self.assertNotIn(pvp_location("Vanessa", 8), before)
        self.assertNotIn(monster_location("Vanessa", 6, "Legendary"), before)
        self.ctx.items_received += [NetworkItem(legendary_id, 0, 0, 0), NetworkItem(EVENT_RARITY_ID, 0, 0, 0)]
        after = in_logic()
        self.assertIn(monster_location("Vanessa", 6, "Legendary"), after)
        self.assertIn(pvp_location("Vanessa", 13), after)
        self.assertNotIn(pvp_location("Vanessa", 14), after)


class TestAdminRestart(ClientTestBase):
    """Owner, 2026-10-07: the client asks to restart as administrator when the game (Tempo launcher) runs as one."""

    def test_the_new_client_reconnects_to_the_same_slot_without_the_password_on_the_command_line(self) -> None:
        from ..client import admin_relaunch
        self.ctx.server_address, self.ctx.auth, self.ctx.password = "archipelago.gg:55897", "Some One", "secret"
        with mock.patch("Utils.is_frozen", return_value=True):
            program, parameters, _folder = admin_relaunch(self.ctx)
        self.assertEqual(parameters, '"The Bazaar Client" -- --connect archipelago.gg:55897 --name "Some One" '
                                     '--no-overlay')
        self.assertNotIn("secret", parameters)
        with mock.patch("Utils.is_frozen", return_value=False):  # from source: python Launcher.py "The Bazaar Client"
            self.assertIn('Launcher.py" "The Bazaar Client" -- --connect', admin_relaunch(self.ctx)[1])


class TestCreatedItems(ClientTestBase):
    """Owner, 2026-10-07: the created_items option - cards the game makes (spawned by another card, or transformed
    outside a fight) are allowed (0), allowed only in the special cases (1), or judged like any card (2)."""

    def setUp(self) -> None:
        super().setUp()
        from ..data import CARDS_BY_GUID
        self.scrap, self.myrrh = CARDS_BY_GUID[SCRAP], CARDS_BY_GUID[MYRRH]
        self.shelter = CARDS_BY_GUID[TEMPORARY_SHELTER]
        self.ctx.slot_data["lock_items"] = [BASE_ID + c.ap_id for c in (LOCKED, self.scrap, self.myrrh)]
        self.now = 1000.0
        from types import SimpleNamespace
        from .. import client
        patcher = mock.patch.object(client, "time", SimpleNamespace(monotonic=lambda: self.now))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.play(RunStarted("Vanessa"))

    def level(self, value: int) -> None:
        self.ctx.slot_data["created_items"] = value

    def look(self, *cards, state: str = "Choice") -> None:
        """Memory shows these (instance, guid) cards on the board."""
        from ..memreader import Snapshot
        board = tuple((slot, guid, instance) for slot, (instance, guid) in enumerate(cards))
        self.ctx.handle_snapshot(Snapshot(state, None, (), board=board))  # the whole memory path

    def spawn(self, instance: str, guid: str, *others) -> None:
        """A card appears with no log line and stays past the grace period."""
        self.look(*others, (instance, guid))
        self.now += 3
        self.look(*others, (instance, guid))

    def test_allowed_spawned_locked_card_never_blocks_and_gets_no_padlock(self) -> None:
        self.ctx.slot_data["created_items"] = 0  # Allowed
        self.look()  # memory's first look at the run
        self.spawn("itm_s", LOCKED.guid)
        self.assertIsNone(self.ctx.blocked_reason())
        self.assertIn("itm_s", self.ctx.run["transformed"])

    def test_locked_spawned_locked_card_blocks_until_sold(self) -> None:
        self.level(2)
        self.look()
        self.spawn("itm_s", LOCKED.guid)
        self.assertIn("UNTIL", self.ctx.blocked_reason())
        self.play(CardSold("itm_s"))
        self.assertIsNone(self.ctx.blocked_reason())

    def test_a_bought_card_seen_by_memory_before_its_log_line_is_no_spawn(self) -> None:
        self.level(0)
        self.look()
        self.look(("itm_b", LOCKED.guid))
        self.now += 1
        self.play(CardGained(LOCKED.guid, "itm_b", True))  # the log line, inside the grace period
        self.now += 3
        self.look(("itm_b", LOCKED.guid))
        self.assertIn("UNTIL", self.ctx.blocked_reason())  # a bought locked card, judged as always
        self.assertNotIn("itm_b", self.ctx.run.get("transformed", []))

    def test_cards_there_at_memorys_first_look_are_not_judged(self) -> None:
        self.level(2)
        self.now += 5
        self.look(("itm_old", LOCKED.guid))
        self.now += 5
        self.look(("itm_old", LOCKED.guid))
        self.assertIsNone(self.ctx.blocked_reason())

    def test_special_cases_allow_a_fixed_spawn_of_a_sold_card_but_not_a_random_one(self) -> None:
        self.level(1)
        self.play(CardGained(self.shelter.guid, "itm_shelter", False))
        self.look(("itm_shelter", self.shelter.guid))
        self.play(CardSold("itm_shelter"))
        self.spawn("itm_scrap", self.scrap.guid)
        self.assertIsNone(self.ctx.blocked_reason())  # Temporary Shelter always gives Scrap
        self.spawn("itm_r", LOCKED.guid, ("itm_scrap", self.scrap.guid))
        self.assertIn("UNTIL", self.ctx.blocked_reason())  # nothing you have always makes this one

    def test_special_cases_free_a_sold_packages_reward_once(self) -> None:
        """Owner, 2026-11-13: Farai's "HELP WANTED: Urgent deliveries" packages, sold to their merchant, give a random
        item - "these rewards should be a special case". One package, one free card."""
        package = MITTELS_PACKAGE
        self.level(1)
        self.look()
        self.play(CardGained(package, "itm_pkg", False))  # Farai's event hands it over (a logged gain)
        self.look(("itm_pkg", package))
        self.play(CardSold("itm_pkg"))  # sold to Mittel
        self.spawn("itm_reward", LOCKED.guid)  # its reward: a random enchanted Medium item, locked here
        self.assertIsNone(self.ctx.blocked_reason())
        self.spawn("itm_other", LOCKED.guid, ("itm_reward", LOCKED.guid))  # the package is used up
        self.assertIn("UNTIL", self.ctx.blocked_reason())

    def test_special_cases_free_a_sold_shipments_three_items(self) -> None:
        """Owner, 2026-11-13: Shipment "upon being sold turns into 3 small items, that should be allowed in the
        special cases as well"."""
        from ..data import CARDS_BY_GUID
        shipment = CARDS_BY_GUID[SHIPMENT]
        self.level(1)
        self.look()
        self.play(CardGained(shipment.guid, "itm_ship", False))
        self.look(("itm_ship", shipment.guid))
        self.play(CardSold("itm_ship"))
        rewards = [(f"itm_r{i}", LOCKED.guid) for i in range(3)]
        self.look(*rewards)  # all three appear together
        self.now += 3
        self.look(*rewards)
        self.assertIsNone(self.ctx.blocked_reason())
        self.spawn("itm_4th", LOCKED.guid, *rewards)  # a fourth is no reward of it
        self.assertIn("UNTIL", self.ctx.blocked_reason())

    def test_a_packages_reward_is_judged_under_locked(self) -> None:
        package = MITTELS_PACKAGE
        self.level(2)
        self.look()
        self.play(CardGained(package, "itm_pkg", False))
        self.look(("itm_pkg", package))
        self.play(CardSold("itm_pkg"))
        self.spawn("itm_reward", LOCKED.guid)
        self.assertIn("UNTIL", self.ctx.blocked_reason())  # Locked: like every special case but The Cult

    def test_special_cases_free_the_first_reagent_transform_only(self) -> None:
        self.level(1)
        self.look()
        self.play(CardGained(self.myrrh.guid, "itm_m2", False))  # Myrrh itself is locked: held
        self.play(CardTransformed("itm_m2", "itm_potion"))
        self.assertIsNone(self.ctx.blocked_reason())  # held Myrrh transformed away; the result is free
        self.play(CardTransformed("itm_potion", "itm_x"))  # transformed again: not a Reagent - judged
        self.look(("itm_x", LOCKED.guid))
        self.assertIn("UNTIL", self.ctx.blocked_reason())

    def test_locked_transform_into_an_unlocked_card_is_fine_and_into_a_locked_one_blocks(self) -> None:
        self.level(2)
        self.look()
        self.play(CardGained(self.shelter.guid, "itm_a", False), CardTransformed("itm_a", "itm_b"))
        self.look(("itm_b", self.shelter.guid))
        self.assertIsNone(self.ctx.blocked_reason())
        self.play(CardTransformed("itm_b", "itm_c"))
        self.look(("itm_c", LOCKED.guid))
        self.assertIn("UNTIL", self.ctx.blocked_reason())
        self.play(CardTransformed("itm_c", "itm_d"))  # "or transform again into a new item"
        self.look(("itm_d", self.shelter.guid))
        self.assertIsNone(self.ctx.blocked_reason())

    def test_a_transform_undone_with_its_fight_changes_nothing(self) -> None:
        self.level(0)
        self.look()
        self.play(CardGained(LOCKED.guid, "itm_x", False), CardTransformed("itm_x", "itm_y", in_fight=True))
        self.look(("itm_x", LOCKED.guid), state="Combat")  # mid-fight: nothing is judged
        self.now += 4
        self.look(("itm_x", LOCKED.guid), state="Loot")  # after it the old card is back: undone
        self.assertIn("UNTIL", self.ctx.blocked_reason())  # still holding it
        self.assertNotIn("itm_y", self.ctx.run.get("transformed", []))
        self.assertEqual(self.ctx.fight_transforms, {})

    def test_a_transform_when_a_fight_ends_follows_the_rules(self) -> None:
        """Owner, 2026-10-07: Assembly Line's end-of-fight transform "should follow the transform special case
        rules" - the log writes it before the replay ends, memory shows it stayed."""
        self.level(1)
        self.look()
        self.play(CardGained(self.shelter.guid, "itm_a", False), CardTransformed("itm_a", "itm_friend", in_fight=True))
        self.look(("itm_friend", LOCKED.guid), state="Loot")
        self.assertIn("UNTIL", self.ctx.blocked_reason())  # not a Reagent: judged
        self.assertNotIn("itm_a", self.ctx.run["inventory"])

    def test_the_cult_is_free_even_under_locked(self) -> None:
        """Owner, 2026-10-07: "It should be treated as a special case to allow"."""
        from ..logparser import EncounterEntered, EncounterLeft
        self.level(2)
        self.look()
        self.play(EncounterEntered("bf1594cc-7f65-4236-b95f-ed2f521739de"), CardGained(LOCKED.guid, "itm_core", False))
        self.spawn("itm_s", LOCKED.guid, ("itm_core", LOCKED.guid))
        self.play(EncounterLeft())
        self.assertIsNone(self.ctx.blocked_reason())

    def test_vending_machine_counts_like_soda_machine(self) -> None:
        from ..data import CARDS_BY_GUID
        self.level(1)
        machine, flavour = CARDS_BY_GUID[VENDING_MACHINE], CARDS_BY_GUID[MYSTERY_FLAVOR]
        self.ctx.slot_data["lock_items"].append(BASE_ID + flavour.ap_id)
        self.play(CardGained(machine.guid, "itm_v", False))
        self.look(("itm_v", machine.guid))
        self.spawn("itm_drink", flavour.guid, ("itm_v", machine.guid))
        self.assertIsNone(self.ctx.blocked_reason())

    def test_wink_and_the_cult_are_free_under_special_cases_mandala_is_not(self) -> None:
        from ..logparser import EncounterEntered, EncounterLeft
        self.level(1)
        self.look()
        wink, cult = "3e4c4f1a-fe5d-4e38-887a-08666ce36e71", "bf1594cc-7f65-4236-b95f-ed2f521739de"
        self.play(EncounterEntered(wink), CardGained(self.shelter.guid, "itm_a", False),
                  CardTransformed("itm_a", "itm_b"), EncounterLeft())
        self.assertIn("itm_b", self.ctx.run["transformed"])
        self.play(EncounterEntered(cult), CardGained(LOCKED.guid, "itm_core", False), EncounterLeft())
        self.assertIsNone(self.ctx.blocked_reason())
        self.play(EncounterEntered("255ae0fa-f203-4e9f-855d-e090e6937b5b"),  # Mandala
                  CardGained(self.shelter.guid, "itm_c", False), CardTransformed("itm_c", "itm_d"), EncounterLeft())
        self.look(("itm_d", LOCKED.guid))
        self.assertIn("UNTIL", self.ctx.blocked_reason())

    def test_special_cases_free_soda_machines_drinks(self) -> None:
        """Owner, 2026-10-07: "soda machine should be in the rule 2 selected cases list" (it picks at random)."""
        from ..data import CARDS_BY_GUID
        self.level(1)
        soda, flavour = CARDS_BY_GUID[SODA_MACHINE], CARDS_BY_GUID[MYSTERY_FLAVOR]
        self.ctx.slot_data["lock_items"].append(BASE_ID + flavour.ap_id)
        self.play(CardGained(soda.guid, "itm_soda", False))
        self.look(("itm_soda", soda.guid))
        self.spawn("itm_drink", flavour.guid, ("itm_soda", soda.guid))
        self.assertIsNone(self.ctx.blocked_reason())
        self.level(2)
        self.spawn("itm_drink2", flavour.guid, ("itm_soda", soda.guid), ("itm_drink", flavour.guid))
        self.assertIn("UNTIL", self.ctx.blocked_reason())  # not under Locked

    def test_mandala_turning_a_reagent_is_free_under_special_cases_anything_else_is_judged(self) -> None:
        """Owner, 2026-10-07: Mandala (it transforms your leftmost item) follows the special cases - a Reagent's first
        transform is free there - and is otherwise judged."""
        from ..logparser import EncounterEntered, EncounterLeft
        mandala = "255ae0fa-f203-4e9f-855d-e090e6937b5b"
        self.level(1)
        self.look()
        self.play(EncounterEntered(mandala), CardGained(self.myrrh.guid, "itm_m", False),
                  CardTransformed("itm_m", "itm_p"), EncounterLeft())
        self.look(("itm_p", LOCKED.guid))
        self.assertIsNone(self.ctx.blocked_reason())
        self.play(EncounterEntered(mandala), CardTransformed("itm_p", "itm_q"), EncounterLeft())
        self.look(("itm_q", LOCKED.guid))
        self.assertIn("UNTIL", self.ctx.blocked_reason())

    def test_memory_off_lets_a_waiting_transform_through(self) -> None:
        self.level(2)
        self.play(CardGained(self.shelter.guid, "itm_a", False), CardTransformed("itm_a", "itm_b"))
        self.now += 11
        self.ctx.judge_created(None)
        self.assertIn("itm_b", self.ctx.run["transformed"])
        self.assertIsNone(self.ctx.blocked_reason())



class TestDisconnectedNeverCrashes(TestShopPadlocks):
    """Review 2026-11-11: the memory reader, the commands and the overlay's buttons keep running while the client
    isn't connected (slot_data empty). Old-seed defaults used to cover that by accident; now NOT_CONNECTED_SETTINGS does,
    and nothing is locked or judged meanwhile (as before)."""

    def test_every_entry_point_runs_with_no_seed(self) -> None:
        from ..client import BazaarCommandProcessor
        from ..logparser import EncounterEntered
        from ..memreader import HeroPrefs
        self.ctx.slot_data = {}  # the connection dropped mid-run
        self.ctx.overlay.reset_mock()
        self.ctx.handle_snapshot(self.snapshot(self.row))
        self.ctx.handle_snapshot(self.snapshot(self.row, state="Choice"))
        self.ctx.handle_snapshot(None)
        self.ctx.handle_board_ui(None)
        self.ctx.handle_board_open(True)
        self.ctx.handle_board_open(False)
        self.ctx.handle_menu_layers(0)
        self.ctx.handle_hero_prefs(HeroPrefs(True, frozenset()))
        self.ctx.menu_hero = "Vanessa"
        self.ctx.handle_encounter(EncounterEntered(self.merchant))
        self.ctx.refresh_padlocks()
        self.ctx.refresh_held()
        self.ctx.update_status()
        self.ctx.use_bypass(LOCKED.guid)
        self.assertIn("NOT CONNECTED", self.ctx.status_line()[0])
        self.assertIsNone(self.ctx.menu_data())  # no hero panel without a seed
        self.assertEqual(self.ctx.tracker_data(), {})
        self.ctx.on_package("ReceivedItems", {"index": 1, "items": [NetworkItem(BASE_ID + LOCKED.ap_id, 0, 0, 0)]})
        processor = BazaarCommandProcessor(self.ctx)
        for command in ("/status", "/locked", f"/where {LOCKED.name}", "/tracker", "/guide"):
            processor(command)
        padlocked = [lock for call in self.ctx.overlay.show_padlocks.call_args_list for lock in call.args[0]]
        self.assertEqual(padlocked, [])  # nothing is locked while there's no seed
        self.assertFalse(self.ctx.overlay.toast.called)  # a refused seed's items never pop up


class TestOtherVersionSeedRefused(ClientTestBase):
    """Owner, 2026-11-11: seeds from another apworld version don't connect; the overlay says why."""

    def test_refused_says_so_then_a_good_seed_connects(self) -> None:
        good = dict(self.ctx.slot_data)
        self.ctx.slot_data = {}
        old = {k: v for k, v in good.items() if k != "slot_data_version"}
        with mock.patch("Utils.async_start") as started:
            self.ctx.on_package("Connected", {"slot_data": old})
        self.assertTrue(started.called)  # the disconnect
        self.assertEqual(self.ctx.slot_data, {})
        self.assertIn("ANOTHER VERSION", self.ctx.status_line()[0])
        with mock.patch.object(self.ctx, "set_notify"), mock.patch("Utils.async_start"):
            self.ctx.on_package("Connected", {"slot_data": good})
        self.assertEqual(self.ctx.slot_data, good)
        self.assertNotIn("ANOTHER VERSION", self.ctx.status_line()[0] or "")
