"""The Use Bypass button under a locked event's padlock (owner 2026-11-30: "Allow bypasses to be used on events, before
you even click on the event"; "The button should appear right under the padlock, yes it can block card art since the
buttons width should be around the same as the padlock"). It fades like a padlock and takes clicks only while solid."""
import queue
import types
import unittest
from unittest import mock

from ..padlocks import Padlock, spot


def ui(**changes):
    base = dict(cards={"c1": (0.4, 0.3, 0.5, 0.5)}, sizes={}, dialog=False, inspecting=False, hovered_card=None,
                monster_items=())
    return types.SimpleNamespace(**{**base, **changes})


class TestWhere(unittest.TestCase):
    def test_right_under_the_padlock_as_wide(self) -> None:
        window, size = (0, 0, 1000, 1000), 56
        lock = spot(Padlock(card="c1"), ui(), window, size)
        button = spot(Padlock(card="c1", kind="bypass", bypass="g"), ui(), window, size)
        self.assertEqual((button[0], button[2]), (lock[0], lock[2]))  # same column, same width
        self.assertGreaterEqual(button[1], lock[3])  # starts under the padlock
        self.assertLess(button[1] - lock[3], size * 0.2)  # right under it


class TestClicks(unittest.TestCase):
    def test_only_a_solid_button_takes_a_click(self) -> None:
        import tkinter
        from ..overlay import _Screen
        from .. import padlocks
        root = tkinter.Tk()
        try:
            used = []
            fake = types.SimpleNamespace(only_over_game=False, game_window=(0, 0, 1280, 720), art_cache_dir=None,
                                         guide_file=None, commands=queue.Queue(), on_bypass=used.append)
            screen = _Screen(fake, tkinter, root)
            screen.relayout((0, 0, 1280, 720))
            screen.locks = [Padlock(card="c1"), Padlock(card="c1", kind="bypass", bypass="evt")]
            screen.padlocks = [screen.new_padlock(), screen.new_padlock()]
            for padlock, lock in zip(screen.padlocks, screen.locks):
                padlock.bypass = lock.bypass
                screen.draw_padlock(padlock, 56, lock.marker, lock.kind)
            screen.padlocks_wanted, screen.padlock_alphas = 2, []
            with mock.patch.object(screen, "padlock_look", return_value=(padlocks.SOLID, "solid")):
                screen.apply_padlock_alphas([])
            self.assertEqual([p.passing for p in screen.padlocks], [True, False])  # the padlock never takes clicks
            screen.click_bypass(screen.padlocks[0])
            screen.click_bypass(screen.padlocks[1])
            self.assertEqual(used, ["evt"])
            with mock.patch.object(screen, "padlock_look", return_value=(padlocks.SEE_THROUGH, "covered")):
                screen.apply_padlock_alphas([])
            self.assertTrue(screen.padlocks[1].passing)  # faded like a padlock: clicks go through
            screen.click_bypass(screen.padlocks[1])
            self.assertEqual(used, ["evt"])
            canvas = screen.padlocks[1].canvas
            self.assertEqual(int(canvas.cget("width")), 56)  # as wide as the padlock
            texts = [canvas.itemcget(i, "text") for i in canvas.find_all() if canvas.type(i) == "text"]
            self.assertEqual(texts, ["Use\nBypass"])
        finally:
            root.destroy()


if __name__ == "__main__":
    unittest.main()
