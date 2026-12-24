"""
Where the monitors are, and keeping windows on them (user, 2026-09-29: the overlay must "NEVER" go off screen).

Every overlay, tracker and pop-up position goes through clamp() before it's applied. Monitor areas come from
Windows in this same process and thread, so they're in the same coordinates as the windows being placed.
"""
import sys
from typing import List, Optional, Tuple

Rect = Tuple[int, int, int, int]  # x, y, width, height


def window_handle(window) -> int:
    """The Windows handle of a Tk window (its outer frame)."""
    return int(window.wm_frame(), 16)


def monitors() -> List[Rect]:
    """Every monitor's full area (Windows only; elsewhere an empty list)."""
    if sys.platform != "win32":
        return []
    import ctypes
    from ctypes import wintypes

    class MonitorInfo(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                    ("dwFlags", wintypes.DWORD)]

    found: List[Rect] = []
    user32 = ctypes.windll.user32

    def add(monitor, _dc, _rect, _data) -> bool:
        info = MonitorInfo()
        info.cbSize = ctypes.sizeof(MonitorInfo)
        # wrapped: a bare int is passed as a 32-bit C int, and a handle above that raised OverflowError and lost the
        # monitor (a player's log, 2026-10-06)
        if user32.GetMonitorInfoW(wintypes.HMONITOR(monitor), ctypes.byref(info)):
            r = info.rcMonitor
            found.append((r.left, r.top, r.right - r.left, r.bottom - r.top))
        return True
    callback = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(wintypes.RECT),
                                  wintypes.LPARAM)(add)
    try:
        user32.EnumDisplayMonitors(None, None, callback, 0)
    except OSError:
        return []
    return found


def overlap(a: Rect, b: Rect) -> int:
    width = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
    height = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
    return max(0, width) * max(0, height)


def monitor_for(rect: Rect, screens: List[Rect]) -> Optional[Rect]:
    """The monitor showing most of `rect`, or None if it's on none of them."""
    best = max(screens, key=lambda screen: overlap(rect, screen), default=None)
    return best if best and overlap(rect, best) else None


def clamp(rect: Rect, area: Rect) -> Rect:
    """`rect` moved (and if needed shrunk) so all of it is inside `area`."""
    x, y, width, height = rect
    ax, ay, aw, ah = area
    width, height = max(1, min(width, aw)), max(1, min(height, ah))
    return max(ax, min(x, ax + aw - width)), max(ay, min(y, ay + ah - height)), width, height


def geometry(rect: Rect) -> str:
    """Tk geometry for a rect ("+-1920" is how Tk takes a monitor left of the main one)."""
    return f"{rect[2]}x{rect[3]}+{rect[0]}+{rect[1]}"


def visible_bounds(window) -> Optional[Rect]:
    """What Windows actually draws of a window (frame and title bar, without the invisible resize border),
    or None if it can't tell (not Windows, not shown yet)."""
    if sys.platform != "win32" or not window.winfo_ismapped():
        return None
    import ctypes
    from ctypes import wintypes
    rect = wintypes.RECT()
    hwnd = window_handle(window)
    try:
        if ctypes.windll.dwmapi.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(rect), ctypes.sizeof(rect)):  # 9: frame
            return None
    except (AttributeError, OSError):
        return None
    return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top


def settle(window, target: Rect, area: Rect) -> None:
    """Put a decorated window so what you see of it (title bar and frame included) is `target`, kept inside
    `area`. Tk sizes the inside of a window, so the frame is measured once it's shown and corrected for."""
    target = clamp(target, area)
    asked = target
    window.geometry(geometry(asked))
    for _ in range(3):  # Windows reports the frame a moment after a change: measure, correct, measure again
        window.update()
        seen = visible_bounds(window)
        if not seen or seen == target:
            return
        asked = (asked[0] + target[0] - seen[0], asked[1] + target[1] - seen[1],
                 max(1, asked[2] + target[2] - seen[2]), max(1, asked[3] + target[3] - seen[3]))
        window.geometry(geometry(asked))


def _add_style(window, flags: int) -> None:
    if sys.platform != "win32":
        return
    import ctypes
    user32 = ctypes.windll.user32
    hwnd = window_handle(window)
    user32.SetWindowLongW(hwnd, -20, user32.GetWindowLongW(hwnd, -20) | flags)  # GWL_EXSTYLE


def handle_scaling_ourselves() -> bool:
    """Tell Windows this thread's windows handle display scaling themselves (per-monitor aware), so Windows never
    stretches them. Call before Tk starts. On a 100% monitor nothing changes. Why (2026-11-25, owner's other PC, two
    monitors at 100%): the overlay ran "DPI unaware", and every colour-keyed window of ours was drawn 1.5x bigger,
    anchored at the second monitor's corner (2560, 0) - pop-up text landed below the screen (owner's screenshot).
    UNPROVEN until that PC's next run. False if this Windows can't (it then stays as before)."""
    if sys.platform != "win32":
        return False
    import ctypes
    try:
        set_context = ctypes.windll.user32.SetThreadDpiAwarenessContext
    except (AttributeError, OSError):
        return False
    set_context.restype, set_context.argtypes = ctypes.c_void_p, [ctypes.c_void_p]
    return bool(set_context(ctypes.c_void_p(-4)))  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2


BASE_DPI = 96  # Windows' 100% display scaling


def dpi_at(x: int, y: int) -> int:
    """The DPI of the monitor at (x, y), or the nearest one: 96 at 100% scaling, 144 at 150%. BASE_DPI if Windows
    can't say (or elsewhere). The Tracker and Item Guide size everything by it, so they look the same size on every
    monitor, like any other app (owner, 2026-11-30: "it should be 0 difference ... when I open microsoft edge, the
    window size is the same in all cases")."""
    if sys.platform != "win32" or not scaling_is_ours():
        return BASE_DPI  # Windows stretches our windows itself (or can't say): scaling them too would do it twice
    import ctypes
    from ctypes import wintypes
    try:
        user32, shcore = ctypes.windll.user32, ctypes.windll.shcore
        user32.MonitorFromPoint.restype = wintypes.HMONITOR
        user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
        monitor = user32.MonitorFromPoint(wintypes.POINT(int(x), int(y)), 2)  # MONITOR_DEFAULTTONEAREST
        dx, dy = ctypes.c_uint(), ctypes.c_uint()
        if shcore.GetDpiForMonitor(wintypes.HMONITOR(monitor), 0, ctypes.byref(dx), ctypes.byref(dy)) != 0:
            return BASE_DPI  # MDT_EFFECTIVE_DPI failed
        return int(dx.value) or BASE_DPI
    except (AttributeError, OSError, ctypes.ArgumentError):
        return BASE_DPI


def scaling_is_ours() -> bool:
    """This thread handles display scaling itself (handle_scaling_ourselves worked: per-monitor aware). False on a
    Windows too old for it, or a thread that never asked: there Windows stretches our windows, as before 2026-11-25,
    and dpi_at stays at BASE_DPI so nothing changes on such a PC."""
    import ctypes
    try:
        user32 = ctypes.windll.user32
        user32.GetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        user32.GetAwarenessFromDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        return user32.GetAwarenessFromDpiAwarenessContext(user32.GetThreadDpiAwarenessContext()) == 2
    except (AttributeError, OSError):
        return False


def dpi_of(window) -> int:
    """dpi_at the centre of a shown window."""
    return dpi_at(window.winfo_rootx() + window.winfo_width() // 2, window.winfo_rooty() + window.winfo_height() // 2)


def px(size: float, dpi: int) -> int:
    """`size` pixels at 100% scaling, at this DPI."""
    return round(size * dpi / BASE_DPI)


def click_through(window) -> None:
    """Mouse clicks pass through the window to whatever is underneath (Windows only; elsewhere a no-op)."""
    _add_style(window, 0x80000 | 0x20)  # WS_EX_LAYERED | WS_EX_TRANSPARENT


def pass_clicks(window, passing: bool) -> None:
    """click_through that can be turned off again (Windows only; elsewhere a no-op)."""
    if sys.platform != "win32":
        return
    import ctypes
    user32 = ctypes.windll.user32
    hwnd = window_handle(window)
    style = user32.GetWindowLongW(hwnd, -20) | 0x80000  # WS_EX_LAYERED
    user32.SetWindowLongW(hwnd, -20, style | 0x20 if passing else style & ~0x20)  # WS_EX_TRANSPARENT


def never_focus(window) -> None:
    """The window never takes the keyboard focus from the game, even when shown or clicked (its buttons and title
    bar still work). Windows only; elsewhere a no-op."""
    window.update_idletasks()
    _add_style(window, 0x08000000)  # WS_EX_NOACTIVATE


def allow_focus(window, allowed: bool) -> None:
    """Lets a never_focus window take the keyboard for a moment (typing in a search box), then gives it back to
    the game. Windows only; elsewhere a no-op."""
    if sys.platform != "win32":
        return
    import ctypes
    user32 = ctypes.windll.user32
    hwnd = window_handle(window)
    style = user32.GetWindowLongW(hwnd, -20)
    user32.SetWindowLongW(hwnd, -20, style & ~0x08000000 if allowed else style | 0x08000000)

