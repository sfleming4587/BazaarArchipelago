"""Every game id written into the code must still be in the game data.

Patch 1.0.13638 (2026-12-23) re-made the Shiny! level-up step under a new id, and "Level Up: Shiny!" quietly locked
nothing. A hand-written id is checked here, so the first test run after updating the game data names any that a
patch dropped or replaced."""
import os
import re
import unittest

from ..data import _raw

GUID = re.compile(r'"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"')
PACKAGE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestGameIdsInCode(unittest.TestCase):
    def test_every_id_in_the_code_is_in_the_game_data(self) -> None:
        known = {c["guid"] for c in _raw["catalog"]}
        found, missing = 0, []
        for name in sorted(os.listdir(PACKAGE)):
            if name.endswith(".py"):
                with open(os.path.join(PACKAGE, name), encoding="utf-8") as f:
                    for number, line in enumerate(f, 1):
                        for guid in GUID.findall(line):
                            found += 1
                            if guid not in known:
                                missing.append(f"{name}:{number} {guid}")
        self.assertTrue(found)  # the search itself works
        self.assertEqual(missing, [], "game ids a patch dropped or replaced - look each up in the new data")
