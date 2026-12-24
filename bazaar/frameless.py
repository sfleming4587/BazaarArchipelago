"""Windows with no Windows frame, moved and resized by parts of our own (owner 2026-11-26, choice "A").

Why: on the owner's other PC (a 100% and a 150% monitor) the tracker - a normal framed window - lost 6 px of width
on every move of a drag (log 2026-11-26 23:20: 712 -> 164 px). Windows and Tk measure a frame differently there, and
each move rounded the window down by the difference. Every frameless overlay window (pop-ups, padlocks, notices)
behaves on that PC: with no frame there is nothing to measure. Used by the tracker and the Item Guide.

All positions are the Tk thread's (screens.handle_scaling_ourselves), the same as every other overlay window, so a
drag and the windows placed beside it never mix two kinds of coordinates.
"""
from typing import Callable, Optional, Tuple

GRIP = "◢"  # the resize corner's mark: a small triangle pointing into the corner


def make_frameless(window, border: str) -> None:
    """No Windows frame (call before the window is first shown); a thin border in `border` so its edge stays
    visible over anything."""
    window.overrideredirect(True)
    window.configure(highlightthickness=2, highlightbackground=border, highlightcolor=border)


def drag_by(window, *handles, on_done: Optional[Callable[[], None]] = None) -> None:
    """Pressing on any of `handles` and moving moves the window with the pointer; on_done once it's let go."""
    grabbed: dict = {}

    def press(event) -> None:
        grabbed["offset"] = (event.x_root - window.winfo_rootx(), event.y_root - window.winfo_rooty())

    def move(event) -> None:
        if "offset" in grabbed:
            dx, dy = grabbed["offset"]
            window.geometry(f"+{event.x_root - dx}+{event.y_root - dy}")

    def release(_event) -> None:
        if grabbed.pop("offset", None) is not None and on_done:
            on_done()

    for handle in handles:
        handle.bind("<ButtonPress-1>", press, add="+")
        handle.bind("<B1-Motion>", move, add="+")
        handle.bind("<ButtonRelease-1>", release, add="+")
        handle.configure(cursor="fleur")


def resize_grip(tk, window, colours: Tuple[str, str], smallest: Callable[[], Tuple[int, int]],
                on_done: Optional[Callable[[], None]] = None):
    """A corner at the window's bottom right that resizes it, never below smallest() (measured when the drag starts:
    what its contents need on this PC, never a fixed number); returns the corner widget. tk: the tkinter module;
    colours: (background, mark)."""
    grip = tk.Label(window, text=GRIP, bg=colours[0], fg=colours[1], cursor="size_nw_se", padx=1, pady=0)
    grip.place(relx=1.0, rely=1.0, anchor="se")
    grabbed: dict = {}

    def press(event) -> None:
        grabbed["from"] = (event.x_root, event.y_root, window.winfo_width(), window.winfo_height(), smallest())

    def move(event) -> None:
        if "from" in grabbed:
            x, y, width, height, least = grabbed["from"]
            window.geometry(f"{max(least[0], width + event.x_root - x)}x{max(least[1], height + event.y_root - y)}")

    def release(_event) -> None:
        if grabbed.pop("from", None) is not None and on_done:
            on_done()

    grip.bind("<ButtonPress-1>", press)
    grip.bind("<B1-Motion>", move)
    grip.bind("<ButtonRelease-1>", release)
    return grip
