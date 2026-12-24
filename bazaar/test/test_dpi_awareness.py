"""The overlay's thread handles display scaling itself, so Windows never stretches its windows (2026-11-25: on the
owner's other PC its colour-keyed windows were drawn 1.5x bigger, pop-up text below the screen)."""
import sys
import threading
import unittest

from ..overlay import dpi_awareness
from ..screens import handle_scaling_ourselves


@unittest.skipUnless(sys.platform == "win32", "Windows only")
class TestOverlayHandlesScaling(unittest.TestCase):
    def test_the_thread_becomes_per_monitor_aware(self) -> None:
        seen = {}

        def run() -> None:  # a thread of its own, as the overlay's Tk thread
            seen["set"] = handle_scaling_ourselves()
            seen["after"] = dpi_awareness()
        thread = threading.Thread(target=run)
        thread.start()
        thread.join()
        self.assertTrue(seen["set"])
        self.assertEqual(seen["after"], "per-monitor")


if __name__ == "__main__":
    unittest.main()
