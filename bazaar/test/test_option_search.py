"""2026-11-25: a level-up option that's in none of the socket lists (the Shiny! orb on the owner's other PC) is
searched for once, found wherever it sits under the transition, placed like an event option when it's a board card,
and looked up straight away where it was last found. A blocked field is never read."""
import unittest
from unittest import mock

from .. import memreader

T, V, A, S, C, D, SECRET = 0x100, 0x200, 0x300, 0x400, 0x500, 0x600, 0x900
CLASSES = {T: 1, V: 2, A: 3, S: 4, C: 5, SECRET: 6}
NAMES = {1: "Transition", 2: "LevelUpView", 3: "Socket[]", 4: "Socket", 5: "EncounterController", 6: "Hidden"}
FIELDS = {1: [("_view", 0x10, False, 0x12, 0), ("steamStuff", 0x18, False, 0x12, 0),
              ("_opponentLevelUpView", 0x28, False, 0x12, 0)],
          2: [("_rewardSlots", 0x10, False, 0x1D, 0)]}
POINTERS = {0x50: T, T + 0x10: V, T + 0x18: SECRET, V + 0x10: A, A + 0x20: S}
UNITY = dict(transform_of=lambda read, c: 0x700, ancestors=lambda read, t: [0x700, 0x701],
             name_of=lambda read, t, cstr: "Orb", shown=lambda read, t: True,
             object_transform=lambda read, go: 0x710, art_scale=lambda read, art: 1.0,
             world=lambda read, t: ((5.0, 6.0, 0.0), None, (1.0, 1.0, 1.0)), faces_camera=lambda matrix, p: True,
             project=lambda matrix, p: (0.4, 0.5))


class TestOptionSearch(unittest.TestCase):
    board_card = True
    card_id = "ste_orb"

    def reader(self) -> memreader.Reader:
        reader = memreader.Reader()
        mono = mock.Mock()
        mono.klass = lambda obj: CLASSES.get(obj, 0)
        mono.name = lambda c: NAMES.get(c)
        mono.parent = lambda c: 0
        mono.fields = lambda c: FIELDS.get(c, [])
        mono.is_a = lambda obj, name: obj == C and self.board_card
        reader.mono = mono
        reader.memory = mock.Mock()
        self.read_at = []
        reader.memory.ptr = lambda address: (self.read_at.append(address), POINTERS.get(address, 0))[1]
        reader.memory.i32 = lambda address: 1 if address == A + 0x18 else 0
        reader.memory.cstr = lambda address, size=64: "name"
        reader.ui_paths = {"statics": {"<TransitionIn>k__BackingField": 0x50}}
        links = {(S, "CardController"): C, (C, "CardData"): D}

        def get(obj, name):
            if (obj, name) not in links:
                raise memreader.ReaderOff(f"field {name} not found")
            return links[obj, name]
        reader._get = get
        reader._instance_id = lambda data: self.card_id if data == D else None
        reader._native = lambda obj: obj
        reader._follow = lambda obj, path: 0x720
        return reader

    def search(self) -> None:
        reader = self.last = self.reader()
        clock = iter([100.0, 101.5])
        with mock.patch.object(memreader.time, "monotonic", lambda: next(clock)), \
                mock.patch.multiple(memreader.unity, **UNITY):
            reader._search_missing(("ste_orb",), "LevelUp")  # first seen: waits a second
            reader._search_missing(("ste_orb",), "LevelUp")  # still missing 1.5 s later: searched

    def test_finds_the_orb_where_it_sits_and_never_reads_a_blocked_field(self) -> None:
        self.search()
        self.assertEqual(self.last.found_options, {"ste_orb": C})  # TransitionIn._view._rewardSlots[0]
        self.assertNotIn(T + 0x18, self.read_at)  # steamStuff: a blocked name, never read
        # owner 2026-11-25 ("Yes, level-ups only"): the offer side's "opponent" fields are looked into here
        self.assertIn(T + 0x28, self.read_at)

    def test_a_found_board_card_is_placed_like_an_event_option(self) -> None:
        self.search()
        out, tracks = {}, {}
        with mock.patch.multiple(memreader.unity, **UNITY):
            self.last._place_found(out, tracks, frozenset({"ste_orb"}), ("matrix",))
        self.assertEqual(out, {"ste_orb": (0.4, 0.5, 0.4, 0.5)})
        self.assertEqual(tracks["ste_orb"], ("point", 0x700))  # the follower keeps it on the orb
        with mock.patch.multiple(memreader.unity, **UNITY):  # off the screen: forgotten
            self.last._place_found({}, {}, frozenset(), ("matrix",))
        self.assertEqual(self.last.found_options, {})

    def test_the_next_orb_is_found_at_once_where_the_last_one_was(self) -> None:
        self.search()
        reader = self.last
        reader.found_options.clear()
        self.card_id = "ste_next"  # a new level-up, its orb in the same place
        with mock.patch.object(memreader.time, "monotonic", lambda: 200.0), \
                mock.patch.multiple(memreader.unity, **UNITY):
            reader._search_missing(("ste_next",), "LevelUp")  # no second of waiting, no walk
        self.assertEqual(reader.found_options, {"ste_next": C})

    def test_anything_but_a_board_card_is_never_placed(self) -> None:
        self.board_card = False
        self.search()
        self.assertEqual(self.last.found_options, {})

    def test_only_level_ups_and_only_orbs(self) -> None:
        reader = self.reader()
        with mock.patch.object(memreader.time, "monotonic", lambda: 100.0):
            for missing, state in ((("ste_orb",), "Encounter"), (("enc_event",), "LevelUp")):
                reader._search_missing(missing, state)
                reader._search_missing(missing, state)
        self.assertEqual(self.read_at, [])  # nothing searched at all


class TestOrbInTheEventsList(unittest.TestCase):
    """2026-11-26 (owner's other PC, log 21_59_31): the Shiny! orb sat in the level-up's events list beside Pip, and
    its read failed on a field its kind lacks (cardVisuals) - dropped with no line, so no padlock. It's placed now."""

    def test_an_option_without_card_art_is_placed(self) -> None:
        reader = memreader.Reader()
        reader.mono = mock.Mock()
        reader.mono.klass, reader.mono.name, reader.mono.parent = (lambda o: 0), (lambda c: "Orb"), (lambda c: 0)
        reader.memory = mock.Mock()
        events, items = 0x1000, 0x2000
        sockets = {items + 0x20: 0x3000, items + 0x28: 0x3100}  # Pip, then the orb
        reader.memory.ptr = lambda a: sockets.get(a, 0)
        links = {(events, "_items"): items, (events, "_size"): 2, (0x3000, "CardController"): 0x4000,
                 (0x3100, "CardController"): 0x4100, (0x4000, "CardData"): 0x5000, (0x4100, "CardData"): 0x5100,
                 (0x4000, "cardVisuals"): 0x720, (0x4000, "mainCamera"): 0x6000, (0x4100, "mainCamera"): 0x6000,
                 (0x9000, "playerItemSockets"): 0, (0x9000, "playerStorageSockets"): 0}

        def get(obj, name):
            if (obj, name) not in links:  # the orb's kind has no cardVisuals, as the real reader says
                raise memreader.ReaderOff(f"field {name} not found")
            return links[obj, name]
        reader._get = get
        reader._offer_sockets = lambda board, name: events if name == memreader.EVENT_SOCKETS else 0
        reader._instance_id = {0x5000: "enc_pip", 0x5100: "ste_orb"}.get
        reader._native = lambda obj: obj
        reader._state_now = lambda: "LevelUp"
        reader.offers_now = ("LevelUp", frozenset({"enc_pip", "ste_orb"}))
        tracks = {}
        with mock.patch.multiple(memreader.unity, camera_matrix=lambda read, c: ("m",), box_rect=lambda *a: None,
                                 **UNITY):
            out = reader._card_rects(0x9000, [], tracks, {})
        self.assertEqual(set(out), {"enc_pip", "ste_orb"})
        self.assertEqual(tracks["ste_orb"][0], "point")


if __name__ == "__main__":
    unittest.main()
