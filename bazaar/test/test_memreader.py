import time
import unittest
from unittest import mock

from .. import memreader
from ..memreader import NoAssemblies, NotReady, Reader, ReaderOff


class TestLoadingGame(unittest.TestCase):
    """2026-10-01: twice the reader looked a few seconds after launch, found no assembly list and switched off for
    the whole session. Soon after the first look at a game that's "still loading"; only later is it a failed check."""

    def attach(self, now: float, error: Exception = NoAssemblies("no list")) -> None:
        with mock.patch.object(memreader, "game_pid", return_value=42), \
                mock.patch.object(memreader, "find_module", return_value=(1, 2)), \
                mock.patch.object(memreader, "Memory"), \
                mock.patch.object(memreader, "Mono", side_effect=error), \
                mock.patch.object(memreader.time, "monotonic", return_value=now), \
                mock.patch.object(memreader.sys, "platform", "win32"):
            self.reader.attach()

    def setUp(self) -> None:
        self.reader = Reader()

    def test_a_missing_list_right_after_launch_is_still_loading(self) -> None:
        with self.assertRaises(NotReady):
            self.attach(1000)
        with self.assertRaises(NotReady):
            self.attach(1000 + memreader.LOADING_SECONDS - 1)

    def test_a_list_still_missing_long_after_is_a_failed_check(self) -> None:
        with self.assertRaises(NotReady):
            self.attach(1000)
        with self.assertRaises(ReaderOff) as caught:
            self.attach(1000 + memreader.LOADING_SECONDS + 1)
        self.assertNotIsInstance(caught.exception, NotReady)

    def test_any_failed_check_right_after_launch_is_still_loading(self) -> None:
        """2026-10-02: "MonoImage.class_cache not found" 5 s after launch turned the reader off for the session;
        it attached fine once the game had loaded."""
        for error in (ReaderOff("MonoImage.class_cache not found"), ValueError("half-written")):
            self.reader = Reader()
            with self.assertRaises(NotReady):
                self.attach(1000, error)
            with self.assertRaises(ReaderOff) as caught:
                self.attach(1000 + memreader.LOADING_SECONDS + 1, error)
            self.assertNotIsInstance(caught.exception, NotReady)


class TestRunTornDown(unittest.TestCase):
    """2026-10-02 (and a friend's v0.9.0 game): "field Attributes not found" 8 s after a concede switched the reader
    off for the session - padlocks were gone until the client restarted."""

    def test_a_run_mid_change_reads_as_no_level_and_stash_not_a_failed_check(self) -> None:
        reader = Reader()
        reader.memory, reader.mono = mock.Mock(), mock.Mock()
        reader.statics = {"<CurrentState>k__BackingField": 1, "<Run>k__BackingField": 2}
        reader.memory.ptr.return_value = 1
        reader.mono.is_a.return_value = True
        fields = {"StateName": "Encounter", "CurrentEncounterId": "guid", "SelectionSet": 0}
        with mock.patch.object(Reader, "_get", lambda self, obj, name: fields[name]), \
                mock.patch.object(Reader, "_stat", side_effect=ReaderOff("field Attributes not found")):
            snapshot = reader.snapshot()
        self.assertEqual(snapshot, memreader.Snapshot("Encounter", "guid", (), None, ()))

    def test_a_losses_read_failure_keeps_level_and_stash(self) -> None:
        """Review 2026-10-06: a patch renaming Run.Losses must only cost the DeathLink-on-loss."""
        reader = Reader()
        reader.memory, reader.mono = mock.Mock(), mock.Mock()
        reader.statics = {"<CurrentState>k__BackingField": 1, "<Run>k__BackingField": 2}
        reader.memory.ptr.return_value = 1
        reader.mono.is_a.return_value = True
        fields = {"StateName": "Encounter", "CurrentEncounterId": "guid", "SelectionSet": 0}
        with mock.patch.object(Reader, "_get", lambda self, obj, name: fields[name]), \
                mock.patch.object(Reader, "_stat", return_value=7), mock.patch.object(Reader, "_container", return_value=()):
            snapshot = reader.snapshot()
        self.assertEqual((snapshot.level, snapshot.losses, snapshot.prestige), (7, None, 7))


class TestRunHero(unittest.TestCase):
    """2026-12-23, patch 1.0.13638: the log stopped naming the hero ("Changing EHero" is gone); memory has it as
    Run.Player.Hero (read live: Mak)."""

    def reader(self, fields: dict) -> Reader:
        reader = Reader()
        reader.memory = mock.Mock()
        reader.statics = {"<Run>k__BackingField": 1}
        reader.memory.ptr.return_value = 0x100
        reader._get = lambda obj, name: fields[obj, name]
        return reader

    def test_the_run_s_hero_by_the_game_s_code(self) -> None:
        self.assertEqual(self.reader({(0x100, "Player"): 0x200, (0x200, "Hero"): "Hero8"}).run_hero(), "Hero8")

    def test_the_run_s_play_mode(self) -> None:
        self.assertEqual(self.reader({(0x100, "PlayMode"): "Tournament"}).run_mode(), "Tournament")

    def test_unreadable_is_none_never_an_error(self) -> None:
        self.assertIsNone(self.reader({(0x100, "Player"): 0}).run_hero())
        self.assertIsNone(self.reader({}).run_hero())  # a field a patch renamed
        self.assertIsNone(Reader().run_hero())  # not attached


class TestMenuHero(unittest.TestCase):
    """2026-12-23, patch 1.0.13638: the menu's picked hero comes from the main menu's HeroSelectDisplay - the one the
    game tags screenToDisplaySkinFor = MainMenu (read live: 5 displays, only that one held Karnok)."""

    def test_only_the_main_menu_s_display_is_read(self) -> None:
        reader = Reader()
        reader.memory, reader.mono = mock.Mock(), mock.Mock()
        reader.menu_display = reader.menu_display_class = 0
        reader.menu_display_searched = -memreader.INPUT_SEARCH_SECONDS
        display = 0x50
        reader.mono.classes.return_value = [display]
        reader.mono.images = {"TheBazaarRuntime": 1}
        reader.mono.name.return_value = "HeroSelectDisplay"
        reader.mono.off = {"class_runtime_info": 0}
        reader.mono.klass.return_value = display
        reader.memory.ptr.return_value = 0x99  # the class's vtable
        # a leftover; the menu before the last run (destroyed, still tagged and holding its hero: owner's screenshot
        # 2026-12-23); the menu's; the collections screen's
        reader.memory.find_pointer.return_value = [0x10, 0x18, 0x20, 0x30]
        fields = {(0x10, "screenToDisplaySkinFor"): None, (0x10, "_selectedHero"): None, (0x10, "m_CachedPtr"): 0,
                  (0x18, "screenToDisplaySkinFor"): "MainMenu", (0x18, "_selectedHero"): "Mak", (0x18, "m_CachedPtr"): 0,
                  (0x20, "screenToDisplaySkinFor"): "MainMenu", (0x20, "_selectedHero"): "Karnok",
                  (0x20, "m_CachedPtr"): 0x900,
                  (0x30, "screenToDisplaySkinFor"): "CollectionsScreen", (0x30, "_selectedHero"): "Mak",
                  (0x30, "m_CachedPtr"): 0x901}
        reader._get = lambda obj, name: fields[obj, name]
        self.assertEqual(reader.menu_hero(), "Karnok")
        self.assertEqual(reader.menu_display, 0x20)
        fields[0x20, "_selectedHero"] = "Hero8"  # picked another hero: read without a new search
        reader.memory.find_pointer.reset_mock()
        self.assertEqual(reader.menu_hero_now(), "Hero8")
        reader.memory.find_pointer.assert_not_called()
        fields[0x20, "m_CachedPtr"] = 0  # the game destroyed it (a new menu after a run): never read again
        self.assertIsNone(reader.menu_hero_now())

    def test_none_until_found(self) -> None:
        self.assertIsNone(Reader().menu_hero_now())


class TestGameRunsAsAdministrator(unittest.TestCase):
    """The Tempo launcher starts the game as administrator (verified 2026-10-07): Windows refuses to let the client
    read it, which used to look like a game that's "still loading" forever."""

    def attach(self, refused: bool) -> None:
        with mock.patch.object(memreader, "game_pid", return_value=42), \
                mock.patch.object(memreader, "needs_admin", return_value=refused), \
                mock.patch.object(memreader, "find_module", return_value=None), \
                mock.patch.object(memreader.sys, "platform", "win32"):
            Reader().attach()

    def test_a_refused_game_asks_for_administrator_not_still_loading(self) -> None:
        with self.assertRaises(memreader.NeedsAdmin):
            self.attach(refused=True)

    def test_a_readable_game_without_mono_yet_is_still_loading(self) -> None:
        with self.assertRaises(NotReady) as caught:
            self.attach(refused=False)
        self.assertNotIsInstance(caught.exception, memreader.NeedsAdmin)


class TestBoardFlagsFoundAfterTheMenu(unittest.TestCase):
    """2026-10-14, watched live: attached at the main menu, the board's classes aren't set up yet, so its on-screen
    flags couldn't be learned - and weren't tried again until the game restarted (no stash padlocks, padlocks inside
    the loading screen). They're learned once a run's board has loaded."""

    def reader(self, learned) -> Reader:
        reader = Reader()
        reader.memory, reader.mono, reader.ui_paths, reader.prefs_path = mock.Mock(), mock.Mock(), None, None
        reader.ui_learn, reader.ui_tried = ("data", "base", {}), 100.0
        reader._learn_ui = mock.Mock(side_effect=learned)
        reader._learn_prefs = mock.Mock(return_value=7)
        return reader

    def test_tried_again_once_a_second_until_found_then_kept(self) -> None:
        paths = {"statics": {}, "drag": 0}
        reader = self.reader([None, paths])
        with mock.patch.object(memreader.time, "monotonic", return_value=100.5):
            reader.ui()
        self.assertEqual(reader._learn_ui.call_count, 0)  # not every read: once a second
        with mock.patch.object(memreader.time, "monotonic", return_value=101.0):
            reader.ui()
        with mock.patch.object(memreader.time, "monotonic", return_value=102.0), \
                mock.patch.object(Reader, "_get", return_value=0):
            reader.ui()
        self.assertEqual(reader._learn_ui.call_count, 2)
        self.assertIs(reader.ui_paths, paths)
        self.assertEqual(reader.prefs_path, 7)  # the hero preferences need the same thing
        with mock.patch.object(memreader.time, "monotonic", return_value=110.0), \
                mock.patch.object(Reader, "_get", return_value=0):
            reader.ui()
        self.assertEqual(reader._learn_ui.call_count, 2)  # found: never looked for again

    def test_the_class_search_runs_once(self) -> None:
        """Searching every class takes ~150 ms; ui() runs on the client's event loop."""
        reader = Reader()
        reader.mono, reader.memory, reader.ui_classes = mock.Mock(), mock.Mock(), ()
        reader.mono.find_class.side_effect = [1, 2]
        reader.mono.learn_static_blocks.return_value = False
        reader.mono.fields.return_value = []
        for _ in range(3):
            self.assertIsNone(reader._learn_ui(0, 0, {}))
        self.assertEqual(reader.mono.find_class.call_count, 2)


class TestInputManagerReplaced(unittest.TestCase):
    """2026-10-14, watched: when a run ends the game replaces its input manager; kept "until the game restarts", the
    hero panel no longer hid under the game's screens on the menu. A gone one is searched for again."""

    def test_a_gone_input_manager_is_found_again(self) -> None:
        reader = Reader()
        reader.memory, reader.mono = mock.Mock(), mock.Mock()
        reader.input_class, reader.input_manager, reader.input_searched = 77, 111, 0.0
        reader.mono.klass.side_effect = lambda obj: {111: 99, 222: 77}.get(obj, 55)  # 111 freed: not the class
        reader.mono.find_class.return_value = 77
        reader.mono.name.return_value = "InputContextStack"
        reader.mono.off = {"class_runtime_info": 0}
        reader.memory.find_pointer.return_value = [222]
        reader.memory.ptr.return_value = 1  # the class's vtable, whatever it is
        fields = {(222, "Context"): 5, (5, "_stack"): 6, (6, "_size"): 1}
        with mock.patch.object(Reader, "_get", lambda self, obj, name: fields.get((obj, name), 0)), \
                mock.patch.object(memreader.time, "monotonic", return_value=1000.0):
            self.assertEqual(reader.menu_layers(), 1)
        self.assertEqual(reader.input_manager, 222)


class TestSnapshotGrace(unittest.TestCase):
    """2026-10-14 sweep: a reading caught half-made at a run's end turned the reader off for the whole session
    (the class of the input manager bug). Failures read as "no screen" while they last under SNAPSHOT_GRACE."""

    def test_a_passing_failure_is_no_screen_and_a_lasting_one_turns_the_reader_off(self) -> None:
        reader = Reader()
        reader.memory = mock.Mock()
        with mock.patch.object(Reader, "_snapshot", side_effect=KeyError("half-made")):
            with mock.patch.object(memreader.time, "monotonic", return_value=100.0):
                self.assertEqual(reader.snapshot(), memreader.Snapshot(None, None, ()))
            with mock.patch.object(memreader.time, "monotonic", return_value=100.0 + memreader.SNAPSHOT_GRACE - 1):
                self.assertEqual(reader.snapshot(), memreader.Snapshot(None, None, ()))
            with mock.patch.object(memreader.time, "monotonic", return_value=100.0 + memreader.SNAPSHOT_GRACE + 1):
                with self.assertRaises(ReaderOff):
                    reader.snapshot()

    def test_a_good_reading_resets_the_clock(self) -> None:
        reader = Reader()
        reader.memory = mock.Mock()
        good = memreader.Snapshot("Encounter", None, ())
        with mock.patch.object(memreader.time, "monotonic", return_value=100.0), \
                mock.patch.object(Reader, "_snapshot", side_effect=KeyError("half-made")):
            reader.snapshot()
        with mock.patch.object(Reader, "_snapshot", return_value=good):
            self.assertEqual(reader.snapshot(), good)
        with mock.patch.object(memreader.time, "monotonic", return_value=100.0 + memreader.SNAPSHOT_GRACE + 1), \
                mock.patch.object(Reader, "_snapshot", side_effect=KeyError("half-made")):
            self.assertEqual(reader.snapshot(), memreader.Snapshot(None, None, ()))  # a new failure, a new grace


class TestFieldLookupsAreRemembered(unittest.TestCase):
    """2026-10-15: one board read took 4-6 ms (3 cards), mostly re-walking class chains; a 144 Hz frame is 6.9 ms."""

    def mono(self, walked):
        mono = memreader.Mono.__new__(memreader.Mono)
        mono.field_index = {}
        mono.fields = lambda c: walked.append(c) or ([("Rig", 0x18, False, 0x12, 0)] if c == 2 else [])
        mono.parent = lambda c: 2 if c == 1 else 0
        return mono

    def test_a_field_is_found_through_the_parents_once(self) -> None:
        walked = []
        mono = self.mono(walked)
        for _ in range(3):
            self.assertEqual(mono.field(1, "Rig"), (0x18, 0x12, 0))
        self.assertEqual(walked, [1, 2])

    def test_a_blocked_name_is_still_refused(self) -> None:
        mono = self.mono([])
        mono.field_index[1, "opponentItemSockets"] = (0x18, 0x12, 0)
        with self.assertRaises(ReaderOff):
            mono.field(1, "opponentItemSockets")


class TestFightBoardNeverInPvP(unittest.TestCase):
    """Owner, 2026-11-09: padlocks on a monster's items in its fight "(Unless its a pvp fight)"; the reader never looks
    at another player (2026-10-14)."""

    def sockets_read(self, state: str, now="same") -> list:
        reader = memreader.Reader()
        reader.memory = mock.Mock()
        reader.offers_now = (state, frozenset())
        reader._get = mock.Mock(return_value=0)
        reader._offer_sockets = mock.Mock(return_value=0)
        reader._state_now = mock.Mock(return_value=state if now == "same" else now)
        reader._card_rects(0x1000, [], {})
        return [c.args[1] for c in reader._offer_sockets.call_args_list]

    def test_a_monster_or_event_fight_reads_the_monsters_items(self) -> None:
        self.assertEqual(self.sockets_read("Combat"), ["opponentItemSockets"])

    def test_a_pvp_fight_reads_nothing_of_the_opponent(self) -> None:
        self.assertEqual(self.sockets_read("PVPCombat"), [])

    def test_a_stale_fight_reading_never_reads_a_pvp_opponent(self) -> None:
        """Review 2026-11-09: the last full snapshot can be ~0.3 s old (or older through failed reads)."""
        self.assertEqual(self.sockets_read("Combat", now="PVPCombat"), [])
        self.assertEqual(self.sockets_read("Combat", now=None), [])


class TestBoardReadFetchesBlocks(unittest.TestCase):
    """2026-10-15: a board read made ~50 calls into Windows per card (0.7 ms a card); a 144 Hz frame is 6.9 ms."""

    def setUp(self) -> None:
        patcher = mock.patch.object(memreader, "READ_BLOCK", 256)  # small blocks keep the made-up memory short
        patcher.start()
        self.addCleanup(patcher.stop)

    def memory(self, fetched, unreadable=()):
        memory = memreader.Memory.__new__(memreader.Memory)
        memory.blocks = None
        game = bytes(range(256)) * 4  # addresses 0x10000.. hold these bytes

        def fetch(address, size):
            fetched.append((address, size))
            if any(address <= u < address + size for u in unreadable):
                return None
            start = address - 0x10000
            return game[start:start + size]
        memory._fetch = fetch
        return memory

    def test_reads_in_one_block_fetch_it_once_and_give_the_same_bytes(self) -> None:
        fetched = []
        memory = self.memory(fetched)
        memory.blocks = {}
        self.assertEqual(memory.read(0x10008, 8), bytes(range(8, 16)))
        self.assertEqual(memory.read(0x100F8, 8), bytes(range(0xF8, 0x100)))
        self.assertEqual(fetched, [(0x10000, 256)])

    def test_a_read_across_two_blocks_or_out_of_one_unreadable_is_fetched_as_asked(self) -> None:
        fetched = []
        memory = self.memory(fetched, unreadable=(0x10180,))
        memory.blocks = {}
        self.assertEqual(memory.read(0x100FC, 8), bytes([0xFC, 0xFD, 0xFE, 0xFF, 0, 1, 2, 3]))
        self.assertEqual(memory.read(0x10108, 4), bytes(range(8, 12)))  # its block can't be read whole: as asked
        self.assertEqual(fetched, [(0x100FC, 8), (0x10100, 256), (0x10108, 4)])

    def test_off_outside_a_board_read(self) -> None:
        fetched = []
        memory = self.memory(fetched)
        memory.read(0x10008, 8)
        memory.read(0x10008, 8)
        self.assertEqual(fetched, [(0x10008, 8)] * 2)  # live values every time


class TestTornBoardReads(unittest.TestCase):
    """2026-11-12 (owner's other PC: padlocks "go away for a bit"): a board read that fails part-way used to read as
    no board at all, hiding every padlock. The last good read now stands for UI_HOLD_SECONDS."""

    def reader(self, last_age: float) -> Reader:
        reader = Reader()
        reader.memory, reader.ui_paths = mock.Mock(), {"statics": {}}  # every read fails (no statics)
        reader.last_ui = (time.monotonic() - last_age, "last good read")
        return reader

    def test_a_torn_read_keeps_the_last_good_one(self) -> None:
        self.assertEqual(self.reader(0.0).ui(), "last good read")

    def test_a_lasting_failure_is_no_read(self) -> None:
        self.assertIsNone(self.reader(memreader.UI_HOLD_SECONDS + 0.05).ui())


class TestReadBlocksPerThread(unittest.TestCase):
    """2026-11-12: the gear search now runs on a worker thread while ui() reads; one read's block cache must never
    be seen (or switched off) by the other thread."""

    def test_each_thread_has_its_own(self) -> None:
        import threading
        memory = memreader.Memory.__new__(memreader.Memory)
        memory.blocks = {1: b"x"}
        seen = []
        worker = threading.Thread(target=lambda: seen.append(memory.blocks))
        worker.start()
        worker.join()
        self.assertEqual(seen, [None])
        self.assertEqual(memory.blocks, {1: b"x"})


class TestTooltipPiecesSwitchedOff(unittest.TestCase):
    """Live test 2026-11-12: hovering a bare Tempo note slot (a SocketEffect) shows only the keyword box, but the big
    tooltip's pieces kept their old rects, switched off - and faded the Black Lipstick's padlock under them."""

    # what the controller's fields point at (native objects), as in TheBazaarRuntime.dll's CardTooltipController
    HEADER, REWARDS, TAGS, PVP = (0.3, 0.4, 0.5, 0.6), (0.3, 0.6, 0.5, 0.8), (0.3, 0.35, 0.5, 0.4), (0.3, 0.6, 0.5, 0.7)

    def pieces(self, on: bool, fields=("headerParent", "tooltipTagController")):
        """A tooltip whose controller has only `fields` set (monsterRewardTooltip.parent for "monsterRewardTooltip").
        Every GameObject is called "x": nothing may be picked by its name (owner 2026-11-16)."""
        owners = {"headerParent": "go_header", "monsterRewardTooltip": "reward_tip", "tooltipTagController": "tags",
                  "_pvpOpponentTooltipViewComponent": "pvp_view"}
        rects = {"t_go_header": self.HEADER, "t_go_rewards": self.REWARDS, "t_tags": self.TAGS, "t_go_pvp": self.PVP}
        reader = Reader()
        reader.memory = mock.Mock()

        def get(obj, name):
            if name == "_currentCard" or obj == "parent" and name == "_cardTooltipController":
                return "tip"
            if obj == "tip" and name in fields:
                return owners[name]
            if obj == "pvp_view" and name == "_parent":
                return "go_pvp"
            return "go_rewards" if obj == "reward_tip" and name == "parent" else 0
        reader._get = get
        reader._native = lambda obj: obj
        with mock.patch.multiple(memreader.unity,
                                 canvas_size=lambda read, t: (1920.0, 1080.0),
                                 name_of=lambda read, t, cstr: "x",
                                 shown=lambda read, t: on,
                                 object_transform=lambda read, go: f"t_{go}" if go else 0,
                                 transform_of=lambda read, c: f"t_{c}" if c else 0,
                                 ui_rect=lambda read, t, canvas: rects[t]):
            return reader._tooltip_pieces("parent", inspecting=False)

    def test_pieces_switched_on_cover(self) -> None:
        self.assertEqual(self.pieces(on=True), (self.HEADER, self.TAGS))

    def test_a_monsters_rewards_box_covers(self) -> None:
        """Owner 2026-11-13: an AP marker stayed solid under a monster's rewards box - it wasn't one of the four item
        boxes the reader knew by name. It's reached through monsterRewardTooltip.parent now."""
        self.assertEqual(self.pieces(on=True, fields=("headerParent", "monsterRewardTooltip")),
                         (self.HEADER, self.REWARDS))

    def test_the_pvp_fight_cards_box_covers(self) -> None:
        """Owner 2026-11-16: hovering the PvP fight about to happen shows a box with information on it. Only its place
        is read - its field is the one named exception to the reader's "opponent" guard."""
        self.assertEqual(self.pieces(on=True, fields=("_pvpOpponentTooltipViewComponent",)), (self.PVP,))
        self.assertTrue(memreader.blocked("_pvpOpponentTooltipViewComponent"))  # still a blocked word, allowed by name
        self.assertIn("_pvpOpponentTooltipViewComponent", memreader.ALLOWED_NAMES)

    def test_pieces_switched_off_cover_nothing(self) -> None:
        self.assertEqual(self.pieces(on=False), ())


class TestOptionArtDrawn(unittest.TestCase):
    """Owner 2026-11-20: no padlock on the Shiny! level-up orb (other PC's log: "card not placed" the whole screen).
    An option's art counts as drawn relative to its own biggest size, never an absolute size (memreader.ART_SHOWN)."""

    def test_an_orb_whose_full_size_is_small_is_drawn(self) -> None:
        self.assertTrue(memreader.art_drawn(0.6, 0.6))  # an absolute 0.9 hid it forever

    def test_shrunk_under_the_stash_is_not_drawn(self) -> None:
        self.assertFalse(memreader.art_drawn(0.0, 1.0))
        self.assertFalse(memreader.art_drawn(0.0, 0.0))  # first seen already shrunk

    def test_popping_back_in_shows_from_half_size(self) -> None:
        self.assertFalse(memreader.art_drawn(0.2, 1.0))
        self.assertTrue(memreader.art_drawn(0.5, 1.0))

    def test_at_rest_after_a_hover_grew_it_is_still_drawn(self) -> None:
        self.assertTrue(memreader.art_drawn(0.6, 0.6 * 1.2))

    def test_no_art_field_is_drawn(self) -> None:
        self.assertTrue(memreader.art_drawn(None, 0.0))


class TestOfferSocketsPlaceByType(unittest.TestCase):
    """Owner 2026-11-20: "the padlock should be on the orb itself" - the Shiny! level-up orb sat in an offer socket on
    the owner's other PC and was read as a card (Rig + BoxCollider), so it was never placed. Items and skills are
    placed as cards; any other controller there (an orb, an event card) at its art's centre, like an event option."""

    CLASSES = {1: ("ItemController", 10), 10: ("CardController", 0), 2: ("SkillController", 10),
               3: ("EncounterController", 10), 4: ("RewardController", 10), 5: ("FancyOrb", 3), 6: ("BigSword", 1)}

    def reader(self, offered_class: int) -> Reader:
        reader = memreader.Reader()
        mono = mock.Mock()
        mono.klass = lambda obj: offered_class if obj == 0x500 else 0
        mono.name = lambda c: self.CLASSES[c][0]
        mono.parent = lambda c: self.CLASSES[c][1]
        reader.mono = mono
        reader.memory = mock.Mock()
        reader.memory.i32 = lambda address: 1  # one socket in each array
        reader.memory.ptr = lambda address: 0x400 if address == 0x320 else 0  # the skill array's socket
        reader.offers_now = ("LevelUp", frozenset({"ste_orb"}))
        fields = {(0x1000, "playerItemSockets"): 0, (0x1000, "playerStorageSockets"): 0, (0x400, "CardController"): 0x500,
                  (0x500, "CardData"): 0x600}
        reader._get = lambda obj, name: fields.get((obj, name), 0x700)
        reader._offer_sockets = lambda board, name: 0x300 if name == "opponentSkillSockets" else 0
        reader._instance_id = lambda data: "ste_orb"
        reader._native = lambda obj: obj
        reader._state_now = lambda: "LevelUp"
        reader.camera = ("matrix",)
        return reader

    def placed(self, offered_class: int) -> dict:
        with mock.patch.multiple(memreader.unity, camera_matrix=lambda read, camera: ("matrix",),
                                 transform_of=lambda read, c: c, object_transform=lambda read, go: go,
                                 shown=lambda read, t: True, art_scale=lambda read, art: 1.0,
                                 world=lambda read, t: ((5.0, 6.0, 0.0), None, (1.0, 1.0, 1.0)),
                                 faces_camera=lambda matrix, placed: True, project=lambda matrix, p: (0.4, 0.5),
                                 box_rect=lambda *a: (0.1, 0.1, 0.3, 0.4)):
            return self.reader(offered_class)._card_rects(0x1000, [], {})

    def test_an_orb_in_an_offer_socket_is_placed_at_its_centre(self) -> None:
        for klass in (3, 4, 5):  # an event card, a reward, anything else
            self.assertEqual(self.placed(klass), {"ste_orb": (0.4, 0.5, 0.4, 0.5)}, self.CLASSES[klass][0])

    def test_items_and_skills_are_still_placed_as_cards(self) -> None:
        for klass in (1, 2, 6):  # an item, a skill, an item subclass
            self.assertEqual(self.placed(klass), {"ste_orb": (0.1, 0.1, 0.3, 0.4)}, self.CLASSES[klass][0])
