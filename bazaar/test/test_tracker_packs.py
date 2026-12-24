"""The Tracker's card packs (owner 2026-11-30): "show which card packs are locked/unlocked in the tracker ... It should
show the cards in each as well"; "pictures are necessary, the squares color should just be grey always, and instead of
a square use a card icons as the hover, it is not any check so using a square would be misleading"."""
import unittest

from NetUtils import NetworkItem

from ..items import BASE_ID, PACKS_BY_ITEM, item_name_to_id
from .test_client import ClientTestBase

VANESSA_PACKS = [(name, pack) for name, pack in PACKS_BY_ITEM.items() if pack.hero == "Vanessa"]


class TestPackData(ClientTestBase):
    def test_each_heros_packs_in_the_seed_locked_until_received(self) -> None:
        (first_name, first), (_, second) = VANESSA_PACKS[:2]
        self.ctx.slot_data["lock_items"] += [BASE_ID + first.ap_id, BASE_ID + second.ap_id]
        self.ctx.items_received.append(NetworkItem(item_name_to_id[first_name], 0, 0, 0))
        packs = self.ctx.tracker_data()["Vanessa"]["packs"]
        self.assertEqual([(p.name, p.unlocked, p.cards) for p in packs],
                         [(first.name, True, first.cards), (second.name, False, second.cards)])
        self.assertEqual(self.ctx.tracker_data()["Dooley"]["packs"], [])  # no Dooley pack in this seed


class TestPackIcon(unittest.TestCase):
    def setUp(self) -> None:
        import tkinter
        from ..data import HEROES
        from ..tracker import TrackedPack, Tracker
        self.root = tkinter.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.asked = []
        image = tkinter.PhotoImage(master=self.root, width=20, height=30)

        def picture(key, height):
            self.asked.append((key, height))
            return None if key == self.missing else image
        self.tracker = Tracker(tkinter, self.root, lambda: (0, 0, 1920, 1080), picture=picture)
        (_, first), (_, second) = VANESSA_PACKS[:2]
        self.missing = second.cards[0]  # a picture not ready yet
        self.packs = [TrackedPack(first.name, True, first.cards), TrackedPack(second.name, False, second.cards)]
        self.tracker.update({h: {"in_seed": True, "unlocked": True, "checks": [], "done": 0, "total": 1, "cards": 1,
                                 "cards_unlocked": 0, "packs": self.packs if h == "Vanessa" else []} for h in HEROES})
        self.tracker.open()
        self.root.update()

    def icon(self, hero):
        from ..tracker import PACKS
        canvas = self.tracker.canvases[hero]
        return canvas, canvas.find_withtag(PACKS)

    def test_shown_grey_only_for_a_hero_with_packs(self) -> None:
        from ..tracker import PACK_GREY
        canvas, items = self.icon("Vanessa")
        self.assertTrue(items)
        self.assertTrue(all(canvas.itemcget(i, "state") == "normal" for i in items))
        self.assertTrue(all(canvas.itemcget(i, "fill") == PACK_GREY for i in items))  # grey, unlocked or not
        canvas, items = self.icon("Dooley")
        self.assertTrue(all(canvas.itemcget(i, "state") == "hidden" for i in items))

    def test_hover_lists_each_pack_with_its_cards_pictures(self) -> None:
        from ..tracker import PACKS
        self.tracker.show_popup("Vanessa", PACKS)
        self.root.update()
        texts = []

        def walk(widget):
            for child in widget.winfo_children():
                if child.winfo_class() == "Label":
                    texts.append((child.cget("text"), bool(child.cget("image"))))
                walk(child)
        walk(self.tracker.popup)
        pictures = sum(has for _, has in texts)
        self.assertEqual(pictures, len(self.packs[0].cards) + len(self.packs[1].cards) - 1)  # all but the missing one
        joined = " ".join(t for t, _ in texts)
        self.assertIn(self.packs[0].name, joined)
        self.assertIn("unlocked", joined)
        self.assertIn("locked", joined.replace("unlocked", ""))
        self.assertIn("Card packs", joined)

    def test_a_picture_arriving_redraws_the_open_list(self) -> None:
        from ..tracker import PACKS
        self.tracker.show_popup("Vanessa", PACKS)
        before = len(self.asked)
        self.tracker.art_ready(self.missing)
        self.assertGreater(len(self.asked), before)
        self.tracker.hide_popup()
        before = len(self.asked)
        self.tracker.art_ready(self.missing)  # nothing open: nothing drawn
        self.assertEqual(len(self.asked), before)


if __name__ == "__main__":
    unittest.main()
