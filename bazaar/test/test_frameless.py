"""The tracker and the Item Guide without a Windows frame (owner 2026-11-26, choice "A": a framed tracker lost 6 px of
width on every move of a drag on the owner's other PC). Every way they're used, not only the drag: moved by their bar
with no size change, the X, reopening, the tracker's hover list beside the pointer (never under it), the Item Guide's
resize corner, its saved spot, its buttons and its search box."""
import tempfile
import unittest


def drag(widget, root, steps) -> None:
    """Press on `widget`, move by each (dx, dy) in turn, let go - as a mouse drag delivers it."""
    x, y = widget.winfo_rootx() + 5, widget.winfo_rooty() + 5
    widget.event_generate("<ButtonPress-1>", x=5, y=5, rootx=x, rooty=y)
    for dx, dy in steps:
        x, y = x + dx, y + dy
        widget.event_generate("<B1-Motion>", x=5, y=5, rootx=x, rooty=y)
        root.update()
    widget.event_generate("<ButtonRelease-1>", x=5, y=5, rootx=x, rooty=y)
    root.update()


class TrackerBase(unittest.TestCase):
    def setUp(self) -> None:
        import tkinter
        from ..data import HEROES
        from ..tracker import SQUARES, TrackedCheck, Tracker
        self.root = tkinter.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.tracker = Tracker(tkinter, self.root, lambda: (0, 0, 1920, 1080))
        checks = [TrackedCheck(kind, 1, "Bronze", kind, "green") for kind, *_ in SQUARES]
        self.tracker.update({h: {"in_seed": True, "unlocked": True, "checks": checks, "done": 3, "total": 30,
                                 "cards": 140, "cards_unlocked": 12} for h in HEROES})
        self.tracker.open()
        self.root.update()

    def bar(self):
        return self.tracker.win.grid_slaves(row=0, column=0)[0]


class TestTrackerFrameless(TrackerBase):
    def test_no_windows_frame(self) -> None:
        self.assertTrue(self.tracker.win.overrideredirect())

    def test_dragged_by_its_bar_it_moves_and_never_changes_size(self) -> None:
        win = self.tracker.win
        size, at = (win.winfo_width(), win.winfo_height()), (win.winfo_rootx(), win.winfo_rooty())
        title = [w for w in self.bar().winfo_children() if w.winfo_class() == "Label"][0]
        drag(title, self.root, [(3, 2)] * 40)  # 40 moves: a framed window lost 6 px on each
        self.assertEqual((win.winfo_width(), win.winfo_height()), size)
        self.assertEqual((win.winfo_rootx(), win.winfo_rooty()), (at[0] + 120, at[1] + 80))

    def test_its_x_closes_it_and_it_reopens_where_it_was(self) -> None:
        win = self.tracker.win
        drag(self.bar(), self.root, [(10, 10)])
        at = (win.winfo_rootx(), win.winfo_rooty())
        x = [w for w in self.bar().winfo_children() if w.winfo_class() == "Button"][0]
        drag(x, self.root, [(50, 50)])  # pressing X never drags the window
        self.assertEqual((win.winfo_rootx(), win.winfo_rooty()), at)
        x.invoke()
        self.root.update()
        self.assertFalse(self.tracker.is_open())
        self.tracker.open()
        self.root.update()
        self.assertTrue(self.tracker.is_open())
        self.assertEqual((win.winfo_rootx(), win.winfo_rooty()), at)

    def test_the_hover_list_opens_beside_the_pointer_never_under_it(self) -> None:
        """The flicker the owner saw (2026-11-26): a list under the pointer makes it "leave" the square, over and over."""
        canvas = self.tracker.canvases["Vanessa"]
        x1, y1, x2, y2 = canvas.coords(self.tracker.squares["Vanessa", "day"])
        px, py = canvas.winfo_rootx() + int((x1 + x2) / 2), canvas.winfo_rooty() + int((y1 + y2) / 2)

        class Event:
            x_root, y_root = px, py
        self.tracker.hover("Vanessa", "day", Event())
        self.root.update()
        popup = self.tracker.popup
        self.assertIsNotNone(popup)
        left, top = popup.winfo_rootx(), popup.winfo_rooty()
        inside = left <= px < left + popup.winfo_width() and top <= py < top + popup.winfo_height()
        self.assertFalse(inside)
        self.tracker.unhover()
        self.assertIsNone(self.tracker.popup)


class TestItemGuideFrameless(unittest.TestCase):
    def setUp(self) -> None:
        import tkinter
        from ..shop_guide import ShopGuide
        self.root = tkinter.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.closed = []
        self.guide = ShopGuide.create(tkinter, self.root, tempfile.mkdtemp(), None, (100, 100, 300, 600),
                                      on_art=lambda guid: None, on_closed=lambda: self.closed.append(1))
        self.addCleanup(self.guide.shutdown)
        self.guide.win.deiconify()
        self.guide.fit((100, 100, 300, 600), (0, 0, 1920, 1080))  # docked to the right strip, as the overlay does
        self.root.update()

    def test_no_windows_frame(self) -> None:
        self.assertTrue(self.guide.win.overrideredirect())

    def test_dragged_by_its_top_row_it_moves_keeps_its_size_and_remembers_the_spot(self) -> None:
        win = self.guide.win
        size, at = (win.winfo_width(), win.winfo_height()), (win.winfo_rootx(), win.winfo_rooty())
        drag(self.guide.header, self.root, [(4, 3)] * 30)
        self.assertEqual((win.winfo_width(), win.winfo_height()), size)
        self.assertEqual((win.winfo_rootx(), win.winfo_rooty()), (at[0] + 120, at[1] + 90))
        self.assertEqual(self.guide.moved_to[:2], (at[0] + 120, at[1] + 90))  # you moved it: it stays there

    def test_its_corner_resizes_it_never_below_the_smallest(self) -> None:
        from ..frameless import GRIP
        win = self.guide.win
        grip = [w for w in win.place_slaves() if w.cget("text") == GRIP][0]
        width, height = win.winfo_width(), win.winfo_height()
        drag(grip, self.root, [(10, 20)] * 5)
        self.assertEqual((win.winfo_width(), win.winfo_height()), (width + 50, height + 100))
        self.assertEqual(self.guide.moved_to[2:], (width + 50, height + 100))  # remembered too
        drag(grip, self.root, [(-2000, -2000)])
        self.assertEqual((win.winfo_width(), win.winfo_height()), self.guide.smallest())

    def test_at_its_smallest_its_filters_and_its_x_stay_inside(self) -> None:
        import time
        from ..frameless import GRIP
        win = self.guide.win
        self.guide.fit((100, 100, 700, 600), (0, 0, 1920, 1080))  # docked wide: its title wraps wide...
        self.guide.set_context("Vanessa", [])  # ...and is long - shrunk by hand, it must re-wrap, never push X out
        self.root.update()
        grip = [w for w in win.place_slaves() if w.cget("text") == GRIP][0]
        drag(grip, self.root, [(-2000, -2000)])
        until = time.monotonic() + 1.0  # the re-flow (and the title's re-wrap) waits for the resize to stop
        while time.monotonic() < until:
            self.root.update()
        width = win.winfo_width()
        self.assertEqual(width, self.guide.smallest()[0])
        for row in win.pack_slaves():
            if row.winfo_class() == "Frame":
                self.assertLessEqual(row.winfo_reqwidth(), width, row)
        x = [w for w in self.guide.top.pack_slaves() if w.cget("text") == "X"][0]
        self.assertLessEqual(x.winfo_rootx() + x.winfo_width(), win.winfo_rootx() + width)

    def test_its_buttons_and_search_still_work(self) -> None:
        only = self.guide.only
        before = only.cget("text")
        only.invoke()
        self.assertNotEqual(only.cget("text"), before)
        self.guide.start_typing()
        self.root.update()
        self.assertIs(self.guide.win.focus_get(), self.guide.search)
        self.guide.stop_typing()
        x = [w for w in only.master.pack_slaves() if w.winfo_class() == "Button" and w.cget("text") == "X"][0]
        x.invoke()
        self.assertEqual(self.closed, [1])


if __name__ == "__main__":
    unittest.main()
