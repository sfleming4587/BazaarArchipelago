"""The Tracker and the Item Guide look the same size on every monitor, like any other app (owner 2026-11-30: "it
should be 0 difference between doing it on a 50% or 200% ... when I open microsoft edge, the window size if the same
in all cases"), and the Tracker can be made bigger or smaller by hand, everything inside in the same proportions
(owner 2026-11-30: "have the tracker inside the window always be the same ratio (Like poptracker) but allow me to make
it big or small"). At 100% scaling nothing may change (the main PC's look)."""
import tempfile
import unittest
from unittest import mock

from .test_frameless import TrackerBase, drag


def near(test, value, expected, share=0.06) -> None:
    test.assertLessEqual(abs(value - expected), expected * share, (value, expected))


class TestTheme(unittest.TestCase):
    def test_fonts_and_pixels_unchanged_at_100_percent(self) -> None:
        from ..screens import px
        from ..theme import FONT, font
        self.assertEqual(font(10, 96, "bold"), (FONT, -13, "bold"))  # = 10 pt at Tk's 96 DPI scaling
        self.assertEqual(font(10, 144), (FONT, -20))
        self.assertEqual((px(34, 96), px(34, 144), px(34, 192)), (34, 51, 68))

    def test_never_scaled_twice_where_windows_stretches_our_windows(self) -> None:
        """A PC where the overlay couldn't take over display scaling (older Windows): Windows stretches our windows
        itself, so our own sizing stays at 100% - as before 2026-11-25, never 1.5 x 1.5."""
        import ctypes
        from .. import screens
        with mock.patch.object(screens, "scaling_is_ours", return_value=False), \
                mock.patch.object(ctypes.windll.shcore, "GetDpiForMonitor", side_effect=AssertionError("asked")):
            self.assertEqual(screens.dpi_at(10, 10), screens.BASE_DPI)

    def test_rows_of_gaps_follow_the_scaling(self) -> None:
        from ..shop_guide import MIN_GAP, rows_of
        self.assertEqual(rows_of([50, 50], 100 + MIN_GAP), [(2, [MIN_GAP])])
        self.assertEqual(rows_of([50, 50], 100 + MIN_GAP, 192), [(1, []), (1, [])])  # its gap is 2x: no room


class TestTrackerScaling(TrackerBase):
    def size(self) -> tuple:
        self.root.update()
        return self.tracker.win.winfo_reqwidth(), self.tracker.win.winfo_reqheight()

    def test_dropped_on_a_150_percent_monitor_it_grows_by_half(self) -> None:
        base, win = self.size(), self.tracker.win
        with mock.patch("worlds.bazaar.screens.dpi_of", return_value=144):
            self.tracker.follow_monitor()
        width, height = self.size()
        near(self, width, base[0] * 1.5)
        near(self, height, base[1] * 1.5)
        self.assertIsNot(self.tracker.win, win)  # rebuilt at that scaling
        with mock.patch("worlds.bazaar.screens.dpi_of", return_value=96):
            self.tracker.follow_monitor()
        self.assertEqual(self.size(), base)  # back on 100%: exactly as before

    def test_a_drop_on_the_same_scaling_changes_nothing(self) -> None:
        win, base = self.tracker.win, self.size()
        with mock.patch("worlds.bazaar.screens.dpi_of", return_value=96):
            self.tracker.follow_monitor()
        self.assertIs(self.tracker.win, win)
        self.assertEqual(self.size(), base)

    def test_its_corner_resizes_it_in_proportion_and_the_size_follows_it_to_another_monitor(self) -> None:
        from ..frameless import GRIP
        base = self.size()
        grip = [w for w in self.tracker.win.place_slaves() if w.cget("text") == GRIP][0]
        drag(grip, self.root, [(-base[0] // 4, 0)] * 2)  # half as wide: let go
        width, height = self.size()
        near(self, width, base[0] / 2, 0.1)
        near(self, height / width, base[1] / base[0], 0.08)  # same proportions: its height followed
        with mock.patch("worlds.bazaar.screens.dpi_of", return_value=144):
            self.tracker.follow_monitor()
        near(self, self.size()[0], base[0] * 0.75, 0.1)  # half size, at 150%

    def test_never_bigger_than_its_screen_or_smaller_than_the_least(self) -> None:
        from ..tracker import MIN_ZOOM
        win = self.tracker.win
        win.geometry(f"{win.winfo_reqwidth() * 5}x{win.winfo_reqheight()}")
        self.root.update()
        self.tracker.resized()
        width, height = self.size()
        self.assertLessEqual(width, 1920 * 0.95)
        self.assertLessEqual(height, 1080 * 0.9)
        win = self.tracker.win
        win.geometry("10x10")
        self.root.update()
        self.tracker.resized()
        self.assertEqual(self.tracker.zoom, MIN_ZOOM)


class TestItemGuideScaling(unittest.TestCase):
    def setUp(self) -> None:
        import tkinter
        from ..shop_guide import ShopGuide
        self.root = tkinter.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)  # the picture worker may still write
        self.addCleanup(folder.cleanup)
        with mock.patch("worlds.bazaar.screens.dpi_at", return_value=96):
            self.guide = ShopGuide(tkinter, self.root, folder.name, None, (100, 100, 300, 600), lambda g: None,
                                   lambda: None)
        self.addCleanup(self.guide.shutdown)

    def test_moved_to_a_150_percent_monitor_everything_grows_by_half(self) -> None:
        from ..shop_guide import CARD_HEIGHT
        guide, win = self.guide, self.guide.win
        win.deiconify()
        win.geometry("300x600+100+100")
        self.root.update()
        self.assertEqual(guide.art.height, CARD_HEIGHT)  # 100%: as before
        header_font = guide.header.cget("font")
        before = guide.root.tk.call("font", "actual", header_font, "-size")
        guide.set_dpi(144, resize=True)
        self.root.update()
        self.assertEqual(guide.art.height, round(CARD_HEIGHT * 1.5))  # pictures made at the new height
        self.assertEqual((win.winfo_width(), win.winfo_height()), (450, 900))
        after = guide.root.tk.call("font", "actual", header_font, "-size")
        near(self, abs(int(after)), abs(int(before)) * 1.5, 0.1)  # the same named font, resized in place
        guide.set_dpi(96, resize=False)  # placed by us (docked): its size isn't touched
        self.root.update()
        self.assertEqual((win.winfo_width(), win.winfo_height()), (450, 900))
        self.assertEqual(guide.art.height, CARD_HEIGHT)


if __name__ == "__main__":
    unittest.main()
