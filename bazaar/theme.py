"""Colours and fonts shared by every window the client shows (overlay, Item Guide, tracker)."""
FONT = "Segoe UI"


def font(points: float, dpi: int, *style: str) -> tuple:
    """A Tk font of FONT, `points` big on a monitor of this DPI (screens.dpi_at), in pixels: Tk's own points follow
    one scaling for the whole program, so a window moved to a 150% monitor would keep 100% text. At 96 DPI it is
    exactly the `points` font (measured 2026-11-30: same height and width for 7-12 pt)."""
    return (FONT, -round(points * dpi / 72), *style)

FG = "#ffffff"
ACCENT = "#ffcf5a"  # headings, letters, the windows' borders
GOOD = "#9be39b"  # all good: nothing locked, cards you can buy
WARN = "#ff8a8a"  # something wrong: a locked hero picked, locked cards
MUTED = "#e6d5b8"  # quiet text: the progress line
DIM = "#8a8a8a"  # done, greyed out
WINDOW_BG = "#16141c"  # the Item Guide and the tracker
LOCKED_X = "#e0303a"  # the red cross over a locked card's picture, the padlock on a locked card in a shop
OUTLINE = "#1a0406"  # around the padlock, so it shows on light cards too
# a Sell Trap (owner, 2026-10-01: "more menacing ... like a skull with a flame behind it")
TRAP_BG = "#140405"
# a buff's pop-up (Trap Shield, Lock Bypass: received, used, a trap blocked): yellow, as traps are red (owner 2026-11-30:
# "Buff toast notification should be yellow instead of green, such as the traps being red"); dark, so white text reads
BUFF_BG = "#7a640c"
TRAP_TITLE = "#ff6a1a"
BONE = "#efe6d2"
FLAMES = (("#b3170a", "#ff5a0a", "#ffc43a"), ("#d4200b", "#ff7a14", "#ffe066"), ("#9c1208", "#ff4a05", "#ffb02e"))

# background by how urgent a window is (user 2026-09-28: "not just red, correspondant to the severity")
SEVERITY = {"critical": "#5a0f14",  # checks blocked, DeathLink
            "warning": "#5c3f0c",  # locked cards on sale, a Sell Trap, a locked hero picked
            "info": "#1f2430",  # progress only
            "ok": "#173d24"}  # nothing locked here, an unlock arrived
