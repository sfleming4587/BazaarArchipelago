"""
Reads what The Bazaar's shop is offering right now from the game's memory (see docs/MEMORY-READER.md).

READ-ONLY: the game is opened with PROCESS_VM_READ only - nothing is ever written, injected or hooked. Only the
player's own run is read: static TheBazaar.Data.<CurrentState> (the screen, the encounter, the offered cards) and
Data.Entities (to look the offered cards up). Nothing about seeds, other players or accounts (owner's rules,
2026-09-30): anything with a blocked word in its name is refused.

No Mono offset is hard-coded. Each one is found by probing and checked against names that must be there; if any
check fails the reader turns itself off (ReaderOff) instead of guessing. It's never re-engineered automatically
after a patch (owner, 2026-09-30). Windows only, no Archipelago imports, so it's testable on its own.
"""
import re
import struct
import sys
import threading
import time
import uuid
from typing import Dict, List, NamedTuple, Optional, Sequence, Tuple

from . import unity

GAME_EXE = "TheBazaar.exe"
GAME_WINDOW = ("UnityWndClass", "The Bazaar")  # the game's main window: class and title (seen 2026-10-01)
MONO_DLL = "mono-2.0-bdwgc.dll"
RUN_STATES = ("Choice", "Combat", "Encounter", "EndRunDefeat", "EndRunVictory", "LevelUp", "Loot", "NewRun",
              "Pedestal", "PVPCombat", "Shutdown")  # ERunState in declaration order, matched on screen 2026-09-30
ALLOWED_STATICS = ("<CurrentState>k__BackingField", "Entities", "<Run>k__BackingField")
# The board's own on-screen state, read for the padlocks (owner, 2026-10-01: "apply those useful flags as the
# triggers"). Optional: if any of it can't be found (a patch), ui() says None and the padlocks fall back.
UI_STATICS = ("<TransitionIn>k__BackingField", "<TooltipParentComponent>k__BackingField")
LEVEL_STAT = 15  # your level among the player's stats (seen 2 -> 3 at the first level-up, 2026-09-30)
PRESTIGE_STAT = 9  # 25 at a run's start, down on every PvP loss, 0 when the run is lost (2026-09-30)
# Named exceptions to BLOCKED: your own character-select settings, not RNG (owner, 2026-10-01: Random must warn
# when it can roll a locked hero), and the PvP fight card's info box - only its place on screen, never what it says
# (owner 2026-11-16: "the pvp box comes from hovering the pvp fight about to happen", TOOLTIP_BOXES). Nothing else
# with a blocked word in its name is ever read.
ALLOWED_NAMES = ("_randomHeroEnabled", "_heroExcludedFromRandom", "_pvpOpponentTooltipViewComponent")
BLOCKED = ("seed", "rng", "random", "opponent", "steam", "store", "title", "account", "ticket", "token", "auth")
IDENT = re.compile(r"^[A-Za-z_<][\w<>`.\-|=$@]*$")
STRING, VALUETYPE = 0x0E, 0x11  # MonoTypeEnum


class ReaderOff(Exception):
    """A check failed: the reader stops instead of guessing."""


class NotReady(ReaderOff):
    """The game isn't running or is still loading: nothing wrong, try again later."""


class NeedsAdmin(ReaderOff):
    """The game runs as administrator and this client doesn't, so Windows won't let it read the game (the Tempo
    launcher starts it that way, verified 2026-10-07). Not a patch: the client offers to restart as administrator."""


class NoAssemblies(ReaderOff):
    """The game's assembly list isn't there: still loading, or (if it stays that way) a patch."""


# How long after a launch a missing assembly list still means "loading" (2026-10-01: twice the reader looked a few
# seconds after launch, found no list and switched off for the whole session).
LOADING_SECONDS = 120
SNAPSHOT_GRACE = 10.0  # a snapshot failing this long in a row turns the reader off (see Reader.snapshot)
GEAR_SEARCH_SECONDS = 30.0  # a missing settings gear is searched for at most this often (find_gear)
INPUT_SEARCH_SECONDS = 30.0  # a gone input manager is searched for again at once, then at most this often (menu_layers)
# An event or level-up option's art counts as there at least this share of the biggest it has been seen
# (unity.art_scale): it shrinks to 0 under the stash and pops back. Relative, not absolute (2026-11-20): an absolute
# 0.9 never let the Shiny! orb's padlock show on the owner's other PC (the orb's kind has no art field: _visuals, proven 2026-11-26) - the
# orb art's own size is unknown, and EncounterController pulses and hover-scales it, so its own biggest is its full
# size. Half, so a hover-grown biggest (hoveredScaleMultiplier) never hides it at rest
ART_SHOWN = 0.5
CARD_MIN_HEIGHT = 0.05  # a card shrunk below this (of the game window's height) isn't there: no padlock on a sliver
STRIP_SECONDS = 0.5  # the pop-ups' strip is read at most this often (its anchors don't move; ~0.7 ms a read)
UI_HOLD_SECONDS = 0.1  # a ui() read that fails part-way: the last good one stands this long (see Reader.ui)
UI_RETRY_SECONDS = 1.0  # how often the board's on-screen flags are looked for again until found (see Reader.ui)
# During one board read, memory is fetched in aligned blocks of this size and kept until the read ends: a card's fields
# and its transforms' neighbours sit together, and each fetch is a call into Windows (2026-10-15: ~50 per card, 0.7 ms
# a card; a 144 Hz frame is 6.9 ms). A power of two that divides a page, so a block never spans an unreadable page.
READ_BLOCK = 4096  # one page: measured best of 256 / 1024 / 4096 (2026-10-15, 13 cards: 4.5 / 4.3 / 4.0 ms a read)
FIGHTS = ("Combat", "PVPCombat")
MONSTER_FIGHT = "Combat"  # a monster or event fight; a PvP fight is "PVPCombat" and its opponent is never read
# The merchant's side of the board, read off fights only for the cards on offer to you (owner, 2026-10-14: "no need
# to look at the other players information... just what pertains to our user"), and in a monster/event fight for the
# monster's items (owner, 2026-11-09: padlocks "in every scenario (Unless its a pvp fight)"). Their names hold
# "opponent", which BLOCKED refuses everywhere else.
OFFER_SOCKETS = ("opponentItemSockets", "opponentSkillSockets")
# The event options on a choice screen: a List of EncounterSocketController (recorded 2026-10-15); same rules
EVENT_SOCKETS = "_opponentBoardSocketControllers"
# What sits in an offer socket is placed as a card (its Rig and BoxCollider) only for these controller types (and
# their subclasses, CardController's in TheBazaarRuntime.dll); anything else - an EncounterController, a
# RewardController - is placed like an event option, at its art's centre (2026-11-20: a level-up's Shiny! orb sat in
# an offer socket on the owner's other PC and never got its padlock)
CARD_CONTROLLERS = ("ItemController", "SkillController")
# A right-clicked monster shows its board in the tooltip's MonsterBoardTooltip (recorded 2026-10-15, its items' rects
# matched the owner's video to the pixel). Read only for a monster's card - never a PvP opponent's (they have their
# own view, and the reader never looks at other players).
MONSTER_CARD, MONSTER = "CombatEncounterCard", "TCombatantMonster"
# A tooltip's pieces that cover what's under them (2026-10-14, matched on 4 cards in both views), only while Unity's
# switch (unity.active) has them on: hovering a bare board slot's effect (the Tempo note, a
# SocketEffect) switches all four off but leaves their old rects, which faded a padlock nothing covered (live test
# 2026-11-12). The switch alone isn't enough the other way: the bottom box can be empty yet "on"; the keyword boxes
# go by the right-click flag (see _tooltip_pieces).
# Each box is reached through the tooltip controller's own fields (CardTooltipController in TheBazaarRuntime.dll,
# read 2026-11-16), never by its GameObject's name (owner 2026-11-16: "Dont do that"): a list of the four item boxes'
# names missed a monster's rewards box (an AP marker stayed solid under it, owner 2026-11-13).
# Fields (paths from the controller) holding a box's GameObject:
TOOLTIP_BOXES = (("headerParent",), ("activeTooltipParent",), ("passiveEffectParent",), ("_sellPriceParent",),
                 ("monsterRewardTooltip", "parent"), ("_heroLevelTooltipViewComponent", "_parent"),
                 ("_pvpOpponentTooltipViewComponent", "_parent"))
# ... and a component whose own GameObject is the box: the tags row, the cooldown clock
TOOLTIP_PARTS = (("tooltipTagController",), ("cooldownClock",))


class Offer(NamedTuple):
    instance: str  # the game's instance id, stable while the card exists
    template: Optional[str]  # the card's guid (the same guids as bazaar_data.json); its size comes from there
    kind: Optional[str]  # Item, Skill, EventEncounter, ...


class BoardUI(NamedTuple):
    """What the board is doing on screen right now (each found 2026-10-01 by watching it while the owner played)."""
    hovering: bool  # a card's tooltip is showing (TooltipParentComponent._cardTooltipController._currentCard)
    dragging: bool  # a card is being dragged (CardController.IsAnyCardDragging, static)
    inventory: bool  # your stash is open over the board (BoardManager.activeStorageToy.toyOpen)
    dialog: bool  # the Esc menu or another dialog is open (BoardManager.DialogOpen)
    revealing: bool  # new cards are flipping over (BoardManager._isRevealing)
    stash_moving: bool = False  # your stash is sliding open or shut (BoardManager.StorageMoving)
    # Where things are on screen, from the game's own objects (bazaar/unity.py), as fractions of the game window
    # (left, top, right, bottom). tooltips: the visible pieces of the tooltips showing now (see _tooltip_pieces).
    tooltips: Tuple[Tuple[float, float, float, float], ...] = ()
    dealing: bool = False  # new cards are being dealt: a reroll's old cards dissolve now (BoardManager._cardsBeingDealt)
    hovered_card: Optional[str] = None  # the instance id of the card whose tooltip shows (or is right-clicked)
    dragged_card: Optional[str] = None  # the instance id of the card being dragged
    inspecting: bool = False  # a right-click inspect view is open (_cardTooltipController.isLocked, 2026-10-14)
    # each card's rect by instance id while it faces you: your board, your stash, and what's on offer (not in fights)
    cards: Dict[str, Tuple[float, float, float, float]] = {}
    # the items on a monster's board, right-clicked or fighting you (never PvP): (key, template guid); their rects are
    # in cards under the key
    monster_items: Tuple[Tuple[str, Optional[str]], ...] = ()
    gear: Optional[Tuple[float, float, float, float]] = None  # the settings gear at the top right (find_gear)
    # where pop-ups sit (Reader._toast_strip): (left, centre y, right, centre y), or None off the board
    toast_strip: Optional[Tuple[float, float, float, float]] = None
    # the keyword tray at the bottom left (_legendTrayTooltipComponent), also one of `tooltips`: the Item Guide sits
    # on it and doesn't fade for it (owner 2026-11-13: "Guide stays solid ONLY FROM THIS TRAY")
    keyword_tray: Optional[Tuple[float, float, float, float]] = None
    # event options' (monster, PvP, event cards) width and height, from their BoxCollider: they're placed as a point
    # (cards), and an AP marker sits on their top-right corner (padlocks.spot; read live 2026-11-13: the PvP card's
    # box matched its frame on screen)
    sizes: Dict[str, Tuple[float, float]] = {}


class HeroPrefs(NamedTuple):
    """Your character-select settings (PlayerPreferences.data)."""
    random: bool  # Random is picked
    excluded: frozenset  # heroes you've excluded from Random, by the game's own name (The Dragons are "Hero8")


class Snapshot(NamedTuple):
    state: Optional[str]  # one of RUN_STATES
    encounter: Optional[str]  # the guid of the merchant/event/monster you're at
    offers: Tuple[Offer, ...]  # in the game's own order
    level: Optional[int] = None  # your level (it sets how wide your board is)
    stash: Tuple[Tuple[int, Optional[str], Optional[str]], ...] = ()  # your stash: (first slot 0-9, template, instance id)
    losses: Optional[int] = None  # Run.Losses: PvP fights lost this run, up the moment the fight's replay ends
    prestige: Optional[int] = None  # 0 or less: the run is lost (docs/MEMORY-READER.md, "A lost run is known ...")
    day: Optional[int] = None  # Run.Day: the game's own day, right after a game restart too
    victories: Optional[int] = None  # Run.Victories: PvP fights won this run
    board: Tuple[Tuple[int, Optional[str], Optional[str]], ...] = ()  # your board, like stash (Run.Player.Hand)


def blocked(name: Optional[str]) -> bool:
    return any(word in (name or "").lower() for word in BLOCKED)


# --- the process ------------------------------------------------------------------------------------------------

if sys.platform == "win32":
    import ctypes as C
    import ctypes.wintypes as W

    k32 = C.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.restype = W.HANDLE
    k32.OpenProcess.restype = W.HANDLE
    k32.ReadProcessMemory.argtypes = [W.HANDLE, C.c_void_p, C.c_void_p, C.c_size_t, C.POINTER(C.c_size_t)]
    k32.CloseHandle.argtypes = [W.HANDLE]
    u32 = C.WinDLL("user32", use_last_error=True)
    u32.FindWindowW.restype = W.HWND
    PROCESS_VM_READ, PROCESS_QUERY_INFORMATION, PROCESS_QUERY_LIMITED_INFORMATION = 0x10, 0x400, 0x1000

    class _Region(C.Structure):  # MEMORY_BASIC_INFORMATION
        _fields_ = [("BaseAddress", C.c_void_p), ("AllocationBase", C.c_void_p), ("AllocationProtect", W.DWORD),
                    ("PartitionId", W.WORD), ("RegionSize", C.c_size_t), ("State", W.DWORD), ("Protect", W.DWORD),
                    ("Type", W.DWORD)]
    k32.VirtualQueryEx.argtypes = [W.HANDLE, C.c_void_p, C.POINTER(_Region), C.c_size_t]

    class _ModuleEntry(C.Structure):
        _fields_ = [("dwSize", W.DWORD), ("th32ModuleID", W.DWORD), ("th32ProcessID", W.DWORD),
                    ("GlblcntUsage", W.DWORD), ("ProccntUsage", W.DWORD), ("modBaseAddr", C.c_void_p),
                    ("modBaseSize", W.DWORD), ("hModule", W.HMODULE), ("szModule", W.WCHAR * 256),
                    ("szExePath", W.WCHAR * 260)]


def game_window() -> Optional[Tuple[int, int]]:
    """(window handle, process id) of The Bazaar, or None if it isn't open. Owner, 2026-10-01: the client must not
    touch anything outside the game, so it never lists or opens other programs: it asks Windows for the one window
    with the game's class and title, and only opens that window's process to confirm it's TheBazaar.exe."""
    if sys.platform != "win32":
        return None
    hwnd = u32.FindWindowW(GAME_WINDOW[0], GAME_WINDOW[1])
    if not hwnd:
        return None
    pid = W.DWORD()
    u32.GetWindowThreadProcessId(hwnd, C.byref(pid))
    process = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not process:
        return None
    try:
        name, size = C.create_unicode_buffer(1024), W.DWORD(1024)
        ok = k32.QueryFullProcessImageNameW(process, 0, name, C.byref(size))
        exe = name.value.replace("/", "\\").rsplit("\\", 1)[-1] if ok else ""
    finally:
        k32.CloseHandle(process)
    return (hwnd, pid.value) if exe.lower() == GAME_EXE.lower() else None


def game_pid() -> Optional[int]:
    found = game_window()
    return found[1] if found else None


ERROR_ACCESS_DENIED = 5


def needs_admin(pid: int) -> bool:
    """Windows refuses to let this client open the game for reading (the rights Memory asks for) because the game
    runs as administrator and the client doesn't."""
    handle = k32.OpenProcess(PROCESS_VM_READ | PROCESS_QUERY_INFORMATION, False, pid)
    if handle:
        k32.CloseHandle(handle)
        return False
    return C.get_last_error() == ERROR_ACCESS_DENIED and not C.windll.shell32.IsUserAnAdmin()


def find_module(pid: int, name: str) -> Optional[Tuple[int, int]]:
    snap = k32.CreateToolhelp32Snapshot(0x8 | 0x10, pid)  # TH32CS_SNAPMODULE | TH32CS_SNAPMODULE32
    if not snap or snap == C.c_void_p(-1).value:  # INVALID_HANDLE_VALUE: the game is starting or closing (2026-10-06)
        return None
    entry = _ModuleEntry()
    entry.dwSize = C.sizeof(entry)
    try:
        ok = k32.Module32FirstW(snap, C.byref(entry))
        while ok:
            if entry.szModule.lower() == name.lower():
                return entry.modBaseAddr, entry.modBaseSize
            ok = k32.Module32NextW(snap, C.byref(entry))
    finally:
        k32.CloseHandle(snap)
    return None


class Memory:
    """Reads another process's memory. Every read that can't be done returns None (or 0 for a pointer)."""

    def __init__(self, pid: int) -> None:
        # read-only: reading memory, and (QUERY_INFORMATION) listing its regions to find one object once
        self.handle = k32.OpenProcess(PROCESS_VM_READ | PROCESS_QUERY_INFORMATION | PROCESS_QUERY_LIMITED_INFORMATION,
                                      False, pid)
        if not self.handle:
            raise ReaderOff(f"can't open the game for reading (error {C.get_last_error()})")

    @property
    def blocks(self) -> Optional[dict]:
        """READ_BLOCK-aligned address -> bytes, only during one read (Reader.ui), and only for the thread doing it:
        a search runs on a worker while ui() reads (client.watch_memory). ⚠️ Hot: looked up once per read()."""
        local = self.__dict__.get("local")
        return getattr(local, "blocks", None) if local is not None else None

    @blocks.setter
    def blocks(self, value: Optional[dict]) -> None:
        local = self.__dict__.get("local")
        if local is None:
            local = self.__dict__["local"] = threading.local()
        local.blocks = value

    def close(self) -> None:
        if self.handle:
            k32.CloseHandle(self.handle)
            self.handle = None

    def alive(self) -> bool:
        code = W.DWORD()
        return bool(k32.GetExitCodeProcess(self.handle, C.byref(code))) and code.value == 259  # STILL_ACTIVE

    def read(self, address: int, size: int) -> Optional[bytes]:
        if not address or address < 0x10000 or address > 0x7FFFFFFFFFFF:
            return None
        blocks = self.blocks
        if blocks is not None:
            base = address & ~(READ_BLOCK - 1)
            if address + size <= base + READ_BLOCK:
                block = blocks.get(base, False)
                if block is False:
                    block = blocks[base] = self._fetch(base, READ_BLOCK)
                if block is not None:
                    return block[address - base:address - base + size]
        return self._fetch(address, size)

    def _fetch(self, address: int, size: int) -> Optional[bytes]:
        buffer, got = C.create_string_buffer(size), C.c_size_t()
        if not k32.ReadProcessMemory(self.handle, C.c_void_p(address), buffer, size, C.byref(got)) \
                or got.value != size:
            return None
        return buffer.raw

    def ptr(self, address: int) -> int:
        data = self.read(address, 8)
        return struct.unpack("<Q", data)[0] if data else 0

    def i32(self, address: int) -> Optional[int]:
        data = self.read(address, 4)
        return struct.unpack("<i", data)[0] if data else None

    def u32(self, address: int) -> Optional[int]:
        data = self.read(address, 4)
        return struct.unpack("<I", data)[0] if data else None

    def cstr(self, address: int, size: int = 128) -> Optional[str]:
        data = self.read(address, size) or self.read(address, 32)
        if data is None:
            return None
        try:
            return data.split(b"\0", 1)[0].decode("ascii")
        except UnicodeDecodeError:
            return None

    def find_pointer(self, value: int) -> List[int]:
        """Every 8-byte-aligned address in the game's private read-write memory holding `value` - how an object
        nothing static points to is found by its class's vtable (a few seconds; done once, objects don't move)."""
        key, found, address, region = struct.pack("<Q", value), [], 0, _Region()
        while k32.VirtualQueryEx(self.handle, C.c_void_p(address), C.byref(region), C.sizeof(region)):
            base, size = region.BaseAddress or 0, region.RegionSize
            if region.State == 0x1000 and region.Type == 0x20000 and region.Protect in (0x04, 0x40):  # committed RW
                for offset in range(0, size, 1 << 22):
                    chunk = self.read(base + offset, min(1 << 22, size - offset)) or b""
                    i = chunk.find(key)
                    while i >= 0:
                        if i % 8 == 0:
                            found.append(base + offset + i)
                        i = chunk.find(key, i + 1)
            address = base + size
            if address >= 0x7FFFFFFFFFFF:
                break
        return found

    def mono_string(self, obj: int) -> Optional[str]:
        """A System.String: length at +0x10, UTF-16 text at +0x14."""
        length = self.i32(obj + 0x10) if obj else None
        if length is None or not 0 <= length < 4096:
            return None
        data = self.read(obj + 0x14, length * 2)
        return data.decode("utf-16-le", "replace") if data is not None else None


# --- the Mono runtime ---------------------------------------------------------------------------------------------

class Mono:
    """Finds the Mono runtime's struct offsets by probing; each is checked against names that must be found.
    The traps hit finding them (K-mem1..5) are in docs/MEMORY-READER.md."""

    def __init__(self, memory: Memory, base: int, size: int) -> None:
        self.m, self.lo, self.hi = memory, base, base + size
        self.off: Dict[str, int] = {}
        self.domain = self._root_domain()
        self.images = self._images()
        self.field_cache: Dict[int, list] = {}
        # (class, name) -> field: a lookup walks the class's parents, each step several reads - and the board is
        # read every frame (2026-10-15: one read of it took 4-6 ms with 3 cards, a 144 Hz frame is 6.9 ms)
        self.field_index: Dict[tuple, tuple] = {}

    def _export(self, name: str) -> int:
        m, base = self.m, self.lo
        nt = base + (m.u32(base + 0x3C) or 0)
        exports = base + (m.u32(nt + 0x88) or 0)
        count = m.u32(exports + 0x18) or 0
        functions, names, ordinals = (base + (m.u32(exports + k) or 0) for k in (0x1C, 0x20, 0x24))
        for i in range(count):
            if m.cstr(base + (m.u32(names + 4 * i) or 0), 64) == name:
                ordinal = struct.unpack("<H", m.read(ordinals + 2 * i, 2) or b"\0\0")[0]
                return base + (m.u32(functions + 4 * ordinal) or 0)
        raise ReaderOff(f"export {name} not found")

    def _root_domain(self) -> int:
        function = self._export("mono_get_root_domain")
        code = self.m.read(function, 32) or b""
        i = code.find(b"\x48\x8b\x05")  # mov rax, [rip + disp32]
        if i < 0:
            raise ReaderOff("mono_get_root_domain has unexpected code")
        domain = self.m.ptr(function + i + 7 + struct.unpack("<i", code[i + 3:i + 7])[0])
        if not domain:
            raise NotReady("the game is still loading")
        return domain

    def _list(self, head: int, cap: int) -> List[int]:
        out, node = [], head
        while node and len(out) < cap:
            out.append(self.m.ptr(node))
            node = self.m.ptr(node + 8)
        return out

    def _images(self) -> Dict[str, int]:
        m, loading = self.m, False
        for domain_off in range(0, 0x400, 8):
            assemblies = self._list(m.ptr(self.domain + domain_off), 600)
            if len(assemblies) < 5:
                continue
            for name_off in (0x10, 0x8, 0x18, 0x20):
                names = [m.cstr(m.ptr(a + name_off), 64) for a in assemblies]
                if "mscorlib" in names and "TheBazaarRuntime" in names:
                    image_off = self._image_offset(assemblies[names.index("TheBazaarRuntime")])
                    return {n: m.ptr(a + image_off) for n, a in zip(names, assemblies) if n}
                loading = loading or "mscorlib" in names
        # the list is there but the game's own code isn't loaded yet (seen 2026-10-01, a few seconds after launch)
        if loading:
            raise NotReady("the game is still loading")
        raise NoAssemblies("the game's assembly list wasn't found")

    def _image_offset(self, assembly: int) -> int:
        m = self.m
        for off in range(0x8, 0x100, 8):
            image = m.ptr(assembly + off)
            for name_off in range(0, 0x60, 8):
                s = m.cstr(m.ptr(image + name_off), 260)
                if s and (s == "TheBazaarRuntime" or s.endswith("TheBazaarRuntime.dll")):
                    return off
        raise ReaderOff("MonoAssembly.image not found")

    def _class_cache(self, image: int) -> Tuple[int, int]:
        m = self.m
        if "class_cache" in self.off:
            o = self.off["class_cache"]
            return m.i32(image + o + 0x18) or 0, m.ptr(image + o + 0x20)
        for o in range(0x100, 0x1000, 8):
            if not all(self.lo <= m.ptr(image + o + k) < self.hi for k in (0, 8, 16)):
                continue
            size, count, table = m.i32(image + o + 0x18), m.i32(image + o + 0x1C), m.ptr(image + o + 0x20)
            if size and 0 < size < 1 << 20 and count and 0 < count < 1 << 20 and table:
                self.off["class_cache"] = o
                return size, table
        raise ReaderOff("MonoImage.class_cache not found")

    def _learn_class_offsets(self, heads: Dict[int, int], size: int) -> None:
        m = self.m
        for o in range(0x20, 0x80, 8):
            named = sum(1 for c in heads if IDENT.match(m.cstr(m.ptr(c + o)) or "") and m.cstr(m.ptr(c + o + 8)) is not None)
            if named >= 0.9 * len(heads):
                self.off.update(class_name=o, class_namespace=o + 8)
                break
        else:
            raise ReaderOff("MonoClass.name not found")
        for o in range(0x10, 0x200, 4):  # type_token: 0x02xxxxxx, and token % size == its bucket
            tokens = {c: m.u32(c + o) or 0 for c in heads}
            if all(t >> 24 == 2 and t & 0xFFFFFF for t in tokens.values()) and \
                    sum(1 for c, b in heads.items() if tokens[c] % size == b) >= 0.9 * len(heads):
                self.off["class_token"] = o
                break
        else:
            raise ReaderOff("MonoClass.type_token not found")
        token = self.off["class_token"]
        for o in range(0x80, 0x300, 8):  # next_class_cache: the next class in the same bucket
            links = [(m.ptr(c + o), b) for c, b in heads.items()]
            linked = [(p, b) for (p, b), c in zip(links, heads) if p and p != c]  # K-mem1: skip self-pointers
            if len(linked) >= 3 and all((m.u32(p + token) or 0) % size == b and (m.u32(p + token) or 0) >> 24 == 2
                                        for p, b in linked):
                self.off["class_next"] = o
                return
        raise ReaderOff("MonoClass.next_class_cache not found")

    def classes(self, image: int) -> List[int]:
        size, table = self._class_cache(image)
        heads = {}
        for bucket in range(size):
            c = self.m.ptr(table + 8 * bucket)
            if c:
                heads[c] = bucket
        if "class_next" not in self.off:
            self._learn_class_offsets(heads, size)
        out: List[int] = []
        for c in heads:
            seen = set()
            while c and c not in seen and len(out) < 200000:
                seen.add(c)
                out.append(c)
                c = self.m.ptr(c + self.off["class_next"])
        return out

    def name(self, c: int) -> Optional[str]:
        return self.m.cstr(self.m.ptr(c + self.off["class_name"])) if c else None

    def namespace(self, c: int) -> Optional[str]:
        return self.m.cstr(self.m.ptr(c + self.off["class_namespace"])) if c else None

    def find_class(self, image: str, namespace: str, name: str) -> int:
        if image not in self.images:
            raise ReaderOff(f"assembly {image} not found")
        for c in self.classes(self.images[image]):
            if self.name(c) == name and self.namespace(c) == namespace:
                return c
        raise ReaderOff(f"class {namespace}.{name} not found")

    def learn_parent(self, c: int) -> None:
        """c must derive directly from System.Object."""
        for o in range(0x20, 0x100, 8):
            p = self.m.ptr(c + o)
            if p and self.name(p) == "Object" and self.namespace(p) == "System":
                self.off["class_parent"] = o
                return
        raise ReaderOff("MonoClass.parent not found")

    def parent(self, c: int) -> int:
        p = self.m.ptr(c + self.off["class_parent"])
        return 0 if not p or (self.name(p) == "Object" and self.namespace(p) == "System") else p

    def fields(self, c: int) -> list:
        """[(name, offset, static, type code, type data)] declared on c (not inherited)."""
        if c in self.field_cache:
            return self.field_cache[c]
        m = self.m
        if "class_fields" not in self.off:
            for o in range(0x60, 0x200, 8):
                array = m.ptr(c + o)
                if array and m.ptr(array + 0x10) == c and m.ptr(array + 0x30) == c and \
                        IDENT.match(m.cstr(m.ptr(array + 8)) or ""):
                    self.off["class_fields"] = o
                    break
            else:
                raise ReaderOff(f"MonoClass.fields not found on {self.name(c)}")
        array, out = m.ptr(c + self.off["class_fields"]), []
        for i in range(1000):
            entry = array + 0x20 * i
            if not array or m.ptr(entry + 0x10) != c:
                break
            mono_type = m.ptr(entry)
            bits = m.u32(mono_type + 8) or 0
            out.append((m.cstr(m.ptr(entry + 8)), m.i32(entry + 0x18), bool(bits & 0x10), (bits >> 16) & 0xFF,
                        m.ptr(mono_type)))
        self.field_cache[c] = out
        return out

    def field(self, c: int, name: str) -> tuple:
        """(offset, type code, type data) of an instance field of c or a class it derives from (K-mem5: found
        through the object's own class, which may live in another assembly)."""
        if blocked(name) and name not in ALLOWED_NAMES:
            raise ReaderOff(f"refused to read {name}")
        if (c, name) in self.field_index:
            return self.field_index[c, name]
        start = c
        while c:
            for n, offset, static, code, data in self.fields(c):
                if n in (name, f"<{name}>k__BackingField") and not static:
                    self.field_index[start, name] = offset, code, data
                    return offset, code, data
            c = self.parent(c)
        raise ReaderOff(f"field {name} not found")

    def klass(self, obj: int) -> int:
        return self.m.ptr(self.m.ptr(obj)) if obj else 0

    def is_a(self, obj: int, name: str) -> bool:
        """The object's class is `name` or derives from it. False for anything unreadable (a torn-down object)."""
        try:
            c = self.klass(obj)
            for _ in range(16):  # a garbage parent chain must not loop
                if not c:
                    return False
                if self.name(c) == name:
                    return True
                c = self.parent(c)
        except Exception:
            pass
        return False

    def enum_names(self, c: int) -> List[str]:
        return [n for n, _o, static, _code, _data in self.fields(c) if static and n != "value__"]

    def static_data(self, c: int, expect: Dict[str, str]) -> int:
        """The class's static field block, found by needing at least two statics to hold an object of the
        expected class (K-mem2: one match can be a coincidence). Remembers where it was (see static_block)."""
        m = self.m
        statics = {n: offset for n, offset, static, _c, _d in self.fields(c) if static}
        for info_off in range(0x60, 0x200, 8):
            info = m.ptr(c + info_off)
            vtable = m.ptr(info + 8) if info and info != c else 0  # K-mem1: a MonoClass starts with self-pointers
            if not (vtable and vtable != c and m.ptr(vtable) == c):
                continue
            for vtable_off in range(0x28, 0x1000, 8):
                data = m.ptr(vtable + vtable_off)
                if data and sum(1 for n, want in expect.items() if n in statics and
                                self.name(self.klass(m.ptr(data + statics[n]))) == want) >= 2:
                    self.off.update(class_runtime_info=info_off, static_slot=vtable_off)
                    return data
        raise NotReady("static data not found (the game is still loading?)")

    def learn_static_blocks(self, known: int, check) -> bool:
        """Where any class's statics are: after its vtable's method slots, vt->vtable[klass->vtable_size]
        (K-mem6: a fixed slot only looked right because Data and AnalyticsManager have the same number of
        methods). The method count's place in MonoClass is found from the class whose block is `known`, and
        accepted only if `check(static_block)` agrees on other classes. False if nothing passes."""
        m = self.m
        for at in range(0x10, 0x140, 2):
            count = struct.unpack("<H", m.read(known + at, 2) or b"\0\0")[0]
            array = self.off["static_slot"] - 8 * count
            if 0 < count < 4000 and 0x20 <= array <= 0x80:
                self.off.update(method_count=at, method_array=array)
                if check(self.static_block):
                    return True
        self.off.pop("method_count", None)
        return False

    def static_block(self, c: int) -> int:
        """A class's static field block (0 if the class has none set up yet). Needs learn_static_blocks."""
        m = self.m
        vtable = m.ptr(m.ptr(c + self.off["class_runtime_info"]) + 8)
        if not vtable or m.ptr(vtable) != c:
            return 0
        count = struct.unpack("<H", m.read(c + self.off["method_count"], 2) or b"\0\0")[0]
        return m.ptr(vtable + self.off["method_array"] + 8 * count)


def art_drawn(art: Optional[float], biggest: float) -> bool:
    """An event or level-up option's art (unity.art_scale: None if it has none) is drawn: above 0 and at least
    ART_SHOWN of the biggest it has been seen."""
    return art is None or art > 0 and art >= ART_SHOWN * biggest


# --- the reader ---------------------------------------------------------------------------------------------------

class Reader:
    """attach() once per game start, then snapshot() as often as needed. Both raise ReaderOff."""

    def __init__(self) -> None:
        self.memory: Optional[Memory] = None
        self.first_look: Tuple[int, float] = (0, 0.0)  # (game pid, when the reader first looked at it)
        self.failing_since = 0.0  # when snapshots started failing (0: they aren't)
        self.offers_now: Tuple[Optional[str], frozenset] = (None, frozenset())  # (screen, offer ids), last snapshot
        self.camera: tuple = ()  # the cards' camera, last read (see _card_rects)
        self.camera_native = 0  # ...the camera object itself (positions reads its matrix afresh)
        self.controller_types: Dict[int, bool] = {}  # class -> placed as a card (CARD_CONTROLLERS)
        self.art_biggest: Dict[str, float] = {}  # each event/level-up option's biggest art seen (ART_SHOWN)
        # what the last ui() placed each card by: card -> ("box", rig, box collider) or ("point", art transform),
        # native addresses - so positions() can place just those cards again, cheaply
        self.tracks: Dict[str, tuple] = {}
        self.last_ui: Tuple[float, Optional[BoardUI]] = (0.0, None)  # (when, the last good ui() read)
        self.tooltip_of = 0  # the card whose tooltip the last read saw (a new one counts from its second read)
        self.tooltip_note = ""  # what the last tooltip read found, for the client's log file (_tooltip_pieces)
        self.strip_read: Tuple[float, Optional[tuple]] = (-STRIP_SECONDS, None)  # (when, the pop-ups' strip)

    def attached(self) -> bool:
        return self.memory is not None and self.memory.alive()

    def attach(self) -> None:
        self.close()
        if sys.platform != "win32":
            raise ReaderOff("only works on Windows")
        pid = game_pid()
        if not pid:
            raise NotReady("The Bazaar isn't running")
        # Checked first: a refused module list looks just like a game that's still loading (a player's log, 2026-10-06)
        if needs_admin(pid):
            raise NeedsAdmin("The Bazaar runs as administrator")
        module = find_module(pid, MONO_DLL)
        if not module:
            raise NotReady("the game is still loading")
        memory = Memory(pid)
        if self.first_look[0] != pid:
            self.first_look = (pid, time.monotonic())
        try:
            mono = Mono(memory, *module)
            data = mono.find_class("TheBazaarRuntime", "TheBazaar", "Data")
            mono.learn_parent(data)
            statics = {n: offset for n, offset, static, _c, _d in mono.fields(data) if static}
            base = mono.static_data(data, {"_dataInstance": "Data", "Entities": "Dictionary`2",
                                           "<CurrentState>k__BackingField": "RunState",
                                           "<Run>k__BackingField": "Run"})
        except Exception as error:  # a failed check, or a read that made no sense
            memory.close()
            # Early on, the game may still be filling these structures in (2026-10-02: "class_cache not found" 5 s
            # after "still loading" turned the reader off for the session; it attached fine once loaded).
            if time.monotonic() - self.first_look[1] < LOADING_SECONDS:
                raise NotReady("the game is still loading")
            if isinstance(error, ReaderOff):
                raise
            raise ReaderOff(f"unexpected memory layout ({error!r})")
        self.memory, self.mono = memory, mono
        self.statics = {n: base + statics[n] for n in ALLOWED_STATICS if n in statics}
        if len(self.statics) != len(ALLOWED_STATICS):
            self.close()
            raise ReaderOff("TheBazaar.Data has changed")
        self.enums: Dict[int, List[str]] = {}
        self.ui_learn, self.ui_tried, self.ui_classes = (data, base, statics), time.monotonic(), ()
        self.ui_paths = self._learn_ui(data, base, statics)
        self.board_path = base + statics["<TransitionIn>k__BackingField"] if "<TransitionIn>k__BackingField" in statics \
            else 0
        self.prefs_path = self._learn_prefs()
        self.input_manager = self.input_class = 0  # found when first needed (menu_layers)
        self.gear_button: tuple = ()  # (dialog, its class, the button's Transform, its canvas): find_gear
        self.gear_searched = -GEAR_SEARCH_SECONDS
        self.input_searched = -INPUT_SEARCH_SECONDS  # when the input manager was last searched for
        self.menu_display = self.menu_display_class = 0  # the main menu's hero display (menu_hero)
        self.menu_display_searched = -INPUT_SEARCH_SECONDS

    def _learn_prefs(self) -> Optional[int]:
        """Where PlayerPreferences keeps its data (a static), or None if this game version doesn't match."""
        try:
            prefs = self.mono.find_class("TheBazaarRuntime", "", "PlayerPreferences")
            offset = next(o for n, o, st, _c, _d in self.mono.fields(prefs) if st and n == "data")
            block = self.mono.static_block(prefs) if "method_count" in self.mono.off else 0
            return block + offset if block else None
        except (ReaderOff, StopIteration):
            return None

    def menu_layers(self) -> Optional[int]:
        """How many of the game's own screens are open over the board or menu (settings, stores, chests, character
        select ...): the size of InputManager.Context, the game's stack of input layers - each screen pushes
        "Modal" and pops it when it closes (watched 2026-10-01 with the owner). None if it can't be read. The
        input manager is found by a search (nothing static points to it) and kept while it lives. ⚠️ 2026-10-14: the
        game replaces it when a run ends and it's back on the menu - kept "until the game restarts", the hero panel
        stopped hiding under the game's screens after every run. So a gone one is searched for again, at most every
        INPUT_SEARCH_SECONDS (a search reads a few GB, ~17 s)."""
        if not self.memory:
            return None
        mono, m = self.mono, self.memory
        try:
            if self.input_manager and mono.klass(self.input_manager) != self.input_class:
                self.input_manager = None  # gone: replaced at a run's end
            if not self.input_manager and time.monotonic() - self.input_searched >= INPUT_SEARCH_SECONDS:
                self.input_searched = time.monotonic()
                self.input_class = mono.find_class("TheBazaarRuntime", "TheBazaar.Inputs", "InputManager")
                vtable = m.ptr(m.ptr(self.input_class + mono.off["class_runtime_info"]) + 8)
                for obj in m.find_pointer(vtable) if vtable else []:
                    context = self._get(obj, "Context")
                    if context and mono.name(mono.klass(context)) == "InputContextStack":
                        self.input_manager = obj
                        break
            if not self.input_manager:
                return None
            stack = self._get(self._get(self.input_manager, "Context"), "_stack")
            return self._get(stack, "_size") if stack else None
        except Exception:
            return None

    def menu_hero(self) -> Optional[str]:
        """The hero shown on the main menu, by the game's code (EHero, "Hero8" for The Dragons); None if it can't be
        read. ⚠️ Patch 1.0.13638 (2026-12-23) stopped logging a picked hero ("Changing EHero"), so this is the menu
        panel's source. The game keeps one HeroSelectDisplay per screen that shows a hero; the main menu's is the one
        its own screenToDisplaySkinFor says "MainMenu" (read live: Karnok, the one MainMenuBaseView shows). Nothing
        static points to it, so it's found by a search (~6 s) and kept while it lives, like menu_layers' input
        manager; a gone one is searched for again at most every INPUT_SEARCH_SECONDS."""
        if not self.memory:
            return None
        mono, m = self.mono, self.memory
        try:
            if not self._menu_display_alive() and time.monotonic() - self.menu_display_searched >= INPUT_SEARCH_SECONDS:
                self.menu_display_searched = time.monotonic()
                self.menu_display_class = next(c for c in mono.classes(mono.images["TheBazaarRuntime"])
                                               if mono.name(c) == "HeroSelectDisplay")
                vtable = m.ptr(m.ptr(self.menu_display_class + mono.off["class_runtime_info"]) + 8)
                self.menu_display = next((obj for obj in (m.find_pointer(vtable) if vtable else [])
                                          if mono.klass(obj) == self.menu_display_class and self._menu_display(obj)), 0)
            return self.menu_hero_now()
        except Exception:
            return None

    def menu_hero_now(self) -> Optional[str]:
        """menu_hero without ever searching (cheap enough for the client's fast loop): None until a search found the
        main menu's hero display, or once it's gone."""
        try:
            return self._get(self.menu_display, "_selectedHero") if self._menu_display_alive() else None
        except Exception:
            return None

    def _menu_display_alive(self) -> bool:
        """The main menu's hero display found earlier is still that object (the game may replace it)."""
        return bool(self.memory and self.menu_display and self.mono.klass(self.menu_display) == self.menu_display_class
                    and self._menu_display(self.menu_display))

    def _menu_display(self, obj: int) -> bool:
        """A live main-menu hero display: tagged MainMenu by the game, and not destroyed. ⚠️ Owner's screenshot
        2026-12-23: after a run the game builds a new menu; the old display lingers with the old hero, still tagged
        and "shown", until it's collected - only its native object is gone (m_CachedPtr 0, read live: old Karnok 0,
        new Mak set)."""
        return self._get(obj, "screenToDisplaySkinFor") == "MainMenu" and bool(self._get(obj, "m_CachedPtr"))

    def board_open(self) -> Optional[bool]:
        """Is the game showing a run's board? False on the main menu - even with a run open behind "Resume": the
        game drops its board there (Data.<TransitionIn> empty, back the moment Resume is pressed; watched
        2026-10-14). None when it can't be read."""
        if not self.memory or not self.board_path:
            return None
        try:
            return bool(self.memory.ptr(self.board_path))
        except Exception:
            return None

    def menu_layers_now(self) -> Optional[int]:
        """menu_layers without ever searching (a tenth of a millisecond): None until a search has found the input
        manager, or once it's gone. Cheap enough for the client's fast loop, so the hero panel keeps up with the
        game's screens (owner, 2026-10-14: it took "an extra second to go away")."""
        if not self.memory or not self.input_manager:
            return None
        try:
            if self.mono.klass(self.input_manager) != self.input_class:
                return None
            stack = self._get(self._get(self.input_manager, "Context"), "_stack")
            return self._get(stack, "_size") if stack else None
        except Exception:
            return None

    def hero_prefs(self) -> Optional[HeroPrefs]:
        """Random on or off, and the heroes excluded from it; None if it can't be read."""
        if not self.memory or not self.prefs_path:
            return None
        m = self.memory
        try:
            data = m.ptr(self.prefs_path)
            if not data:
                return None
            table = self._get(data, "_heroExcludedFromRandom")
            excluded = set()
            if table:  # a Dictionary<string, bool>: 24-byte entries (K-mem3)
                entries, count = self._get(table, "_entries"), self._get(table, "_count") or 0
                for i in range(min(count, 50)):
                    entry = entries + 0x20 + 24 * i
                    if (m.i32(entry) or -1) >= 0 and (m.read(entry + 16, 1) or b"\0")[0] == 1:
                        excluded.add(m.mono_string(m.ptr(entry + 8)))
            return HeroPrefs(bool(self._get(data, "_randomHeroEnabled")), frozenset(excluded))
        except Exception:
            return None

    def run_hero(self) -> Optional[str]:
        """The hero of the run the game holds now, by the game's own code (EHero: "Mak", "Hero8" for The Dragons);
        None if it can't be read. ⚠️ Patch 1.0.13638 (2026-12-23) stopped logging "Changing EHero", so memory is the
        only place that says it. After a run ends the game may keep that run here: ask only while a run is going."""
        return self._run_value("Player", "Hero")

    def run_mode(self) -> Optional[str]:
        """The play mode of the run the game holds now (EPlayMode: "Unranked", "Ranked", "Tournament"); None if it
        can't be read. Same caveat as run_hero: only while a run is going."""
        return self._run_value("PlayMode")

    def _run_value(self, *path: str):
        """A value of Data.<Run>, following `path`'s fields; None if anything on the way can't be read."""
        if not self.memory:
            return None
        try:
            value = self.memory.ptr(self.statics["<Run>k__BackingField"])
            for name in path:
                if not value:
                    return None
                value = self._get(value, name)
            return value
        except Exception:
            return None

    def _learn_ui(self, data: int, base: int, statics: Dict[str, int]) -> Optional[dict]:
        """Where the board's on-screen flags are (see BoardUI), or None if this game version doesn't match."""
        mono, m = self.mono, self.memory
        try:
            if not self.ui_classes:  # a search of every class (~150 ms): once, since ui() retries it on the event loop
                self.ui_classes = (mono.find_class("TheBazaarRuntime", "", "BoardManager"),
                                   mono.find_class("TheBazaarRuntime", "", "CardController"))
            board, cards = self.ui_classes
            board_statics = {n: o for n, o, st, _c, _d in mono.fields(board) if st}
            card_statics = {n: o for n, o, st, _c, _d in mono.fields(cards) if st}
            drag = card_statics["<IsAnyCardDragging>k__BackingField"]

            def check(block) -> bool:  # two classes must make sense through the same rule
                token = mono.name(mono.klass(m.ptr(block(board) + board_statics["CancellationToken"])))
                dragging = (m.read(block(cards) + drag, 1) or b"\xff")[0]
                return token == "CancellationTokenSource" and dragging in (0, 1)
            if not mono.learn_static_blocks(data, check):
                return None
            return {"statics": {n: base + statics[n] for n in UI_STATICS}, "drag": mono.static_block(cards) + drag,
                    "dragged": mono.static_block(cards) + card_statics["<DraggedCard>k__BackingField"]}
        except (ReaderOff, KeyError):
            return None

    def ui(self) -> Optional[BoardUI]:
        """The board's on-screen state now, or None if it can't be read (not learned, not on the board)."""
        if self.memory and not self.ui_paths and time.monotonic() - self.ui_tried >= UI_RETRY_SECONDS:
            # 2026-10-14: at the main menu the board's classes aren't set up yet, so learning them fails there;
            # it works once a run's board has loaded (watched live). Learned once, kept for the session.
            self.ui_tried = time.monotonic()
            self.ui_paths = self._learn_ui(*self.ui_learn)
            if self.ui_paths and not self.prefs_path:
                self.prefs_path = self._learn_prefs()  # needs what _learn_ui found (the static blocks)
        if not self.memory or not self.ui_paths:
            return None
        m, paths = self.memory, self.ui_paths
        m.blocks = {}  # READ_BLOCK: fetched once per read
        try:
            transition = m.ptr(paths["statics"]["<TransitionIn>k__BackingField"])
            board = self._get(transition, "_boardManager") if transition else 0
            if not board:
                return None
            toy = self._get(board, "activeStorageToy")
            tooltips = m.ptr(paths["statics"]["<TooltipParentComponent>k__BackingField"])
            tooltip = self._get(tooltips, "_cardTooltipController") if tooltips else 0
            card = self._get(tooltip, "_currentCard") if tooltip else 0
            hovering = bool(card)
            seen, self.tooltip_of = self.tooltip_of, card
            dragging = (m.read(paths["drag"], 1) or b"\0")[0] == 1
            dragged = m.ptr(paths["dragged"]) if dragging else 0
            inventory = bool(toy and self._get(toy, "toyOpen"))
            inspecting = bool(tooltip and self._get(tooltip, "isLocked"))
            fight: list = []
            tracks: Dict[str, tuple] = {}
            sizes: Dict[str, Tuple[float, float]] = {}
            cards = self._card_rects(board, fight, tracks, sizes)
            monster = self._monster_board(tooltip, card) if inspecting and card else ()
            cards.update((key, rect) for key, _template, rect in monster)
            try:
                gear = self._gear_rect()
            except Exception:  # its dialog mid-swap: only the gear falls back to its measured place this read
                gear = None
            if time.monotonic() - self.strip_read[0] >= STRIP_SECONDS:
                try:
                    self.strip_read = (time.monotonic(), self._toast_strip(board))
                except Exception:  # mid-change: pop-ups use their last place this read
                    self.strip_read = (time.monotonic(), None)
            strip = self.strip_read[1]
            ui = BoardUI(hovering=hovering,
                           dragging=dragging,
                           inventory=inventory,
                           dialog=bool(self._get(board, "DialogOpen")),
                           revealing=bool(self._get(board, "_isRevealing")),
                           stash_moving=bool(self._get(board, "StorageMoving")),
                           # a new tooltip's first frame still has its old place (live test 2026-11-12: a padlock
                           # nothing covered flashed see-through for one read), so it counts from its second read
                           tooltips=self._tooltip_pieces(tooltips, inspecting) if hovering and card == seen else (),
                           keyword_tray=self.keyword_tray if hovering and card == seen else None,  # set just above
                           dealing=bool(self._get(board, "_cardsBeingDealt")),
                           hovered_card=self._instance_id(card), dragged_card=self._instance_id(dragged),
                           inspecting=inspecting,
                           cards=cards, sizes=sizes, monster_items=tuple(fight) + tuple((key, template) for key, template, _rect
                                                                           in monster),
                           gear=gear, toast_strip=strip)
            self.last_ui = (time.monotonic(), ui)
            self.tracks = tracks  # swapped whole: positions() may be reading the old one on another thread
            return ui
        except Exception:  # a read that made no sense this time: the last good one stands for UI_HOLD_SECONDS, then
            # none (no padlocks). Every padlock blinked off on a single torn read before (2026-11-12, F1)
            when, last = self.last_ui
            return last if time.monotonic() - when < UI_HOLD_SECONDS else None
        finally:
            m.blocks = None

    def gear_wanted(self) -> bool:
        """Is it time to search for the settings gear (on the board, not found, not searched lately)?"""
        return bool(self.memory and not self.gear_button and self.board_open()
                    and time.monotonic() - self.gear_searched >= GEAR_SEARCH_SECONDS)

    def find_gear(self) -> None:
        """Find the settings gear at the board's top right: FightMenuDialog.SettingButton, a "Btn_Settings" in the
        HUD's 1920x1080 "Buttons" canvas (found 2026-10-15 while the owner's run sat open; its rect matched the gear
        on a capture of the game window to the pixel). Nothing static points to the dialog, so it's searched for like
        the input manager (a few GB, ~17 s; on a worker thread); several exist, the live one's button is switched on.
        Kept while it lives (_gear_rect)."""
        self.gear_searched = time.monotonic()
        mono, m = self.mono, self.memory
        read = m.read
        try:
            dialog_class = mono.find_class("TheBazaarRuntime", "", "FightMenuDialog")
            vtable = m.ptr(m.ptr(dialog_class + mono.off["class_runtime_info"]) + 8)
            for obj in m.find_pointer(vtable) if vtable else []:
                if mono.klass(obj) != dialog_class:
                    continue
                button = self._get(obj, "SettingButton")
                transform = unity.transform_of(read, self._native(button)) if button else 0
                if not transform or not unity.active(read, transform):
                    continue
                canvases = [t for t in unity.ancestors(read, transform) if unity.canvas_size(read, t)[0] >= 1]
                if canvases:  # the outermost one with a size is the screen's canvas (the root's reads ~1e-44)
                    self.gear_button = (obj, dialog_class, transform, canvases[-1])
                    return
        except Exception:
            pass

    def _gear_rect(self) -> Optional[Tuple[float, float, float, float]]:
        """The settings gear as fractions of the game window, while the dialog that owns it lives."""
        if not self.gear_button:
            return None
        dialog, dialog_class, transform, canvas = self.gear_button
        read = self.memory.read
        if self.mono.klass(dialog) != dialog_class or not unity.active(read, transform):
            self.gear_button = ()  # replaced (a new run, the menu): searched for again
            return None
        return unity.ui_rect(read, transform, unity.canvas_size(read, canvas))

    def _toast_strip(self, board: int) -> Optional[Tuple[float, float, float, float]]:
        """Where pop-ups sit (owner, 2026-11-12: over your hero portrait and skills, never the chest or the money
        pile): centred on your portrait, from halfway between your chest and your leftmost skill slot to halfway
        between your rightmost one and your gold - all read from the board (recorded 1080p: chest 490, skill slots
        755-1166, gold 1430, portrait y 920). (left, centre y, right, centre y) as fractions; None until the cards'
        camera is known."""
        read, camera = self.memory.read, self.camera
        if not camera:
            return None

        def at(obj: int):
            placed = unity.world(read, unity.transform_of(read, self._native(obj))) if obj else None
            return unity.project(camera, placed[0]) if placed else None

        chest, gold, portrait = (at(self._get(board, name))
                                 for name in ("playerStashAnchor", "playerBankAnchor", "playerPortraitAnchor"))
        sockets = self._get(board, "playerSkillSockets")
        count = (self.memory.i32(sockets + 0x18) or 0) if sockets else 0
        skills = [p for p in (at(self.memory.ptr(sockets + 0x20 + 8 * i)) for i in range(min(count, 12))) if p]
        if not (chest and gold and portrait and skills):
            return None
        xs = [p[0] for p in skills]
        return (chest[0] + min(xs)) / 2, portrait[1], (max(xs) + gold[0]) / 2, portrait[1]

    def _instance_id(self, card: int) -> Optional[str]:
        """A card's instance id (an object field holding a String)."""
        if not card:
            return None
        value = self._get(card, "InstanceId")
        return self.memory.mono_string(value) if isinstance(value, int) else value

    def _native(self, obj: int) -> int:
        return self.memory.ptr(obj + unity.NATIVE) if obj else 0

    def positions(self, cards: Sequence[str]) -> Dict[str, Tuple[float, float, float, float]]:
        """Where these cards are on screen this instant, placed again from the objects the last ui() found them by
        (tracks): a handful of reads, for padlocks that follow their cards every game frame (owner 2026-11-12: "1
        frame behind", at the game's refresh rate, and cheap). Placing only: whether a card is there at all stays
        ui()'s call - a card that can't be placed now is left out. Any thread (memory blocks are per thread)."""
        memory, tracks, camera = self.memory, self.tracks, self.camera_native
        if not memory or not camera or not cards:
            return {}
        read, out = memory.read, {}
        memory.blocks = {}
        try:
            matrix = unity.camera_matrix(read, camera)
            for card in cards if matrix else ():
                track = tracks.get(card)
                try:
                    placed = unity.world(read, track[1]) if track else None
                    if not placed:
                        continue
                    if track[0] == "point":
                        point = unity.project(matrix, placed[0])
                        if point:
                            out[card] = (point[0], point[1], point[0], point[1])
                    elif unity.faces_camera(matrix, placed):
                        rect = unity.box_rect(read, matrix, track[2], track[1], placed)
                        if rect and rect[3] - rect[1] >= CARD_MIN_HEIGHT:
                            out[card] = rect
                except Exception:  # this card mid-change: left out this time, like in ui()
                    continue
        finally:
            memory.blocks = None
        return out

    def _card_rects(self, board: int, fight: list, tracks: dict,
                    sizes: Optional[dict] = None) -> Dict[str, Tuple[float, float, float, float]]:
        """Each card's rect on screen, by instance id, only while its art can be seen (owner, 2026-10-15: "padlocks
        are to only be seen if the art for what it is supposed to be on top of is there"): switched on and its face
        turned toward you (unity.faces_camera). Your board; your stash (shut, its cards face away under the shop;
        they turn into view as it flips open); what's on offer only off fights, and only the offered cards
        (OFFER_SOCKETS). Through the camera the cards themselves use (CardController.mainCamera). Event options
        too (EVENT_SOCKETS), as a point: the centre of their art, which rides into the big view when one's
        right-clicked (recorded 2026-10-15: within 2 px of the measured spots, and on the big art's centre). In a
        monster or event fight the monster's items too: their (instance id, template) go into `fight`. `tracks` gets
        what each placed card was placed by (see positions)."""
        read, out, matrix = self.memory.read, {}, None
        state, offered = self.offers_now
        fields = ["playerItemSockets", "playerStorageSockets"]
        sources = [self._get(board, f) for f in fields]
        if state not in FIGHTS and offered:
            sources += [self._offer_sockets(board, f) for f in OFFER_SOCKETS]
        # A monster or event fight (never PvP): the monster's items sit in the same sockets as a shop's (recorded
        # 2026-11-09, patch 20.1: Calico's 8 items, rects following their attack animations)
        # ⚠️ offers_now is only as fresh as the last full snapshot (~0.3 s, kept through failed reads): never in PvP
        # is checked against the screen read now too (review 2026-11-09)
        fight_source = self._offer_sockets(board, OFFER_SOCKETS[0]) \
            if state == MONSTER_FIGHT and self._state_now() == MONSTER_FIGHT else 0
        offer_sources = sources[len(fields):]
        sources.append(fight_source)
        sockets_lists = [(s, self.memory.i32(s + 0x18) or 0, s) for s in sources if s]  # arrays: length, items
        events = self._offer_sockets(board, EVENT_SOCKETS) if state not in FIGHTS and offered else 0
        if events:  # a List: _items, _size
            sockets_lists.append((self._get(events, "_items"), self._get(events, "_size") or 0, None))
            if len(self.art_biggest) > len(offered):  # only the options on screen now
                self.art_biggest = {card: v for card, v in self.art_biggest.items() if card in offered}
        seen = set()  # offered cards found in a socket list (the rest: _search_missing)
        for items, count, source in sockets_lists:
            for i in range(min(count, 20) if items else 0):
                try:
                    socket = self.memory.ptr(items + 0x20 + 8 * i)
                    controller = self._get(socket, "CardController") if socket else 0
                    if not controller:
                        continue
                    data = self._get(controller, "CardData")
                    card = self._instance_id(data)
                    seen.add(card)
                    if not card or source not in sources[:len(fields)] and source != fight_source \
                            and card not in offered:
                        continue
                    if source == fight_source:  # on the monster's board whether or not it's placed this read: a
                        fight.append((card, self._get(data, "TemplateId")))  # card unplaced for a frame used to
                        # drop out of the padlock list and back (review 2026-11-12)
                    if not matrix:  # tried card by card: one controller without a camera hid every card (2026-11-12)
                        camera = self._native(self._get(controller, "mainCamera"))
                        matrix = unity.camera_matrix(read, camera) or ()
                        self.camera = matrix or self.camera
                        self.camera_native = camera if matrix else self.camera_native
                    option = source is None or source in offer_sources and not self._card_shaped(controller)
                    if option:  # an event option: no Rig of its own, its socket moves (flips with the stash)
                        # ⚠️ unverified that an option's controller has the camera: then the last one seen (the
                        # camera doesn't move between screens as far as we've seen)
                        matrix = matrix or self.camera
                        transform = unity.transform_of(read, self._native(socket))
                        own = unity.transform_of(read, self._native(controller))
                        visuals = self._visuals(controller)  # EncounterController's art; none on a Shiny! orb's kind
                        art = unity.art_scale(read, unity.object_transform(read, visuals))
                        # drawn: the socket and the option itself on (a level-up orb switches itself off under the
                        # stash; its socket stays on), and its art near its full size (recorded 2026-11-12; ART_SHOWN)
                        biggest = self.art_biggest[card] = max(self.art_biggest.get(card, 0.0), art or 0.0)
                        there = unity.shown(read, transform) and unity.shown(read, own) and art_drawn(art, biggest)
                        placed = unity.world(read, transform) if matrix and there else None
                        facing = placed and unity.faces_camera(matrix, placed)  # the socket says which way it faces
                        art_transform = unity.transform_of(read, self._native(controller)) if facing else 0
                        art = unity.world(read, art_transform) if art_transform else None
                        point = unity.project(matrix, art[0]) if art else None
                        if point:
                            out[card] = (point[0], point[1], point[0], point[1])
                            tracks[card] = ("point", art_transform)
                            collider = self._native(self._get(controller, "BoxCollider")) if sizes is not None else 0
                            box = unity.box_rect(read, matrix, collider, art_transform, art) if collider else None
                            if box:  # its size, for an AP marker on its corner (BoardUI.sizes)
                                sizes[card] = (box[2] - box[0], box[3] - box[1])
                        continue
                    if not unity.shown(read, unity.transform_of(read, self._native(controller))):
                        continue  # switched off: a sold card, the frame before it leaves its slot (recorded 2026-10-15)
                    matrix = matrix or self.camera  # none on this card: the camera last read (it doesn't move)
                    rig = self._native(self._get(controller, "Rig"))
                    placed = unity.world(read, rig) if matrix else None
                    if not placed or not unity.faces_camera(matrix, placed):
                        continue  # turned away: the shop's under an open stash, a shut stash's under the shop
                    collider = self._native(self._get(controller, "BoxCollider"))
                    rect = unity.box_rect(read, matrix, collider, rig, placed)
                    if rect and rect[3] - rect[1] >= CARD_MIN_HEIGHT:  # shrunk away: not there (2026-11-12)
                        out[card] = rect
                        tracks[card] = ("box", rig, collider)
                except Exception:  # this one card is mid-change (dissolving, sold, pooled): only it goes unplaced
                    continue  # this read - one bad card used to throw the whole read away (2026-11-12, F1)
        missing = tuple(sorted(offered - seen)) if offered and state not in FIGHTS else ()
        self._search_missing(missing, state)  # a level-up option in no socket list (the Shiny! orb, 2026-11-25)
        self._place_found(out, tracks, offered, matrix or self.camera)
        return out

    def _place_found(self, out: dict, tracks: dict, offered: frozenset, matrix) -> None:
        """Options the search found outside every socket list (_search_missing, a level-up's Shiny! orb on the owner's
        other PC, 2026-11-25), placed as event options are: at their art's centre, while switched on, their art
        drawn and facing you. Only card controllers are kept by the search (CardController and its kinds: board
        cards, whose place comes from the camera like every other)."""
        found = self.__dict__.setdefault("found_options", {})
        for card in [c for c in found if c not in offered]:  # gone from the screen: forgotten
            del found[card]
        for card, controller in found.items():
            if card in out or not matrix:
                continue
            try:
                read = self.memory.read
                own = unity.transform_of(read, self._native(controller))
                visuals = self._visuals(controller)
                art = unity.art_scale(read, unity.object_transform(read, visuals)) if visuals else None
                biggest = self.art_biggest[card] = max(self.art_biggest.get(card, 0.0), art or 0.0)
                placed = unity.world(read, own) if unity.shown(read, own) and art_drawn(art, biggest) else None
                point = unity.project(matrix, placed[0]) if placed and unity.faces_camera(matrix, placed) else None
                if point:
                    out[card] = (point[0], point[1], point[0], point[1])
                    tracks[card] = ("point", own)
            except Exception:  # mid-change this read: unplaced this read only
                continue

    def _visuals(self, controller: int) -> int:
        """An option's art (EncounterController.cardVisuals), 0 when its kind has none: then it's placed without the
        art-size check (art_drawn(None)). 2026-11-26 (owner's other PC): the Shiny! orb sat in the events list and the
        missing field threw its whole read away, silently - no padlock (proven fixed in game 2026-11-26)."""
        try:
            return self._follow(controller, ("cardVisuals",))
        except ReaderOff:
            return 0

    def _card_shaped(self, controller: int) -> bool:
        """Is this controller an item or a skill (CARD_CONTROLLERS, or a subclass)? Remembered per class."""
        klass = self.mono.klass(controller)
        known = self.controller_types.get(klass)
        if known is None:
            c, known = klass, False
            while c and not known:
                known = self.mono.name(c) in CARD_CONTROLLERS
                c = self.mono.parent(c)
            self.controller_types[klass] = known
        return known

    def _search_missing(self, missing: tuple, state: Optional[str]) -> None:
        """A level-up option in none of the socket lists read (the Shiny! orb on the owner's other PC, 2026-11-25).
        For an EncounterStep option ("ste_" ids) missing on a level-up: first where one was found before this session
        (found_paths: a few reads, so its padlock comes as the screen opens); else, once it has been missing a
        second, walk the board's objects from the transition breadth first (fields, arrays, lists; 4 deep, 0.3 s /
        8000 objects at most) for its card. A board card found (a CardController or a kind of it) is placed from then on
        (_place_found). Fields the reader may never read (blocked) are skipped. The walk runs once per screen."""
        wanted = {c for c in missing if c.startswith("ste_")} if state == "LevelUp" else set()
        found_options = self.__dict__.setdefault("found_options", {})
        wanted -= set(found_options)
        now = time.monotonic()
        due = self.__dict__.setdefault("search_due", [None, 0.0, False])
        if not wanted:
            if not missing:
                due[:] = [None, 0.0, False]
            return
        m = self.memory
        paths = self.__dict__.setdefault("found_paths", set())

        def card_of(obj: int) -> Tuple[Optional[str], int]:
            """A socket's or controller's card - or the card's own data object, held by whatever field it is."""
            for holder in ("CardController", None):
                try:
                    controller = self._get(obj, holder) if holder else obj
                    if controller:
                        return self._instance_id(self._get(controller, "CardData")), controller
                except Exception:
                    continue
            try:
                return self._instance_id(obj), obj
            except Exception:
                return None, 0

        def elements(obj: int) -> Optional[List[int]]:
            name = self.mono.name(self.mono.klass(obj)) or ""
            if name.endswith("[]"):
                return [m.ptr(obj + 0x20 + 8 * i) for i in range(min(m.i32(obj + 0x18) or 0, 64))]
            if name.startswith("List`"):
                items, size = self._get(obj, "_items"), self._get(obj, "_size") or 0
                return [m.ptr(items + 0x20 + 8 * i) for i in range(min(size, 64))] if items else []
            return None

        def field_value(obj: int, wanted_name: str) -> int:
            c = self.mono.klass(obj)
            while c:
                for name, offset, static, _code, _data in self.mono.fields(c):
                    if name == wanted_name and not static:
                        return m.ptr(obj + offset)
                c = self.mono.parent(c)
            return 0

        def keep(card: str, controller: int) -> bool:
            if self.mono.is_a(controller, "CardController"):
                found_options[card] = controller
                return True
            return False

        transition = m.ptr(self.ui_paths["statics"]["<TransitionIn>k__BackingField"])
        for steps in paths:  # where one was found before: straight there
            try:
                obj = transition
                for name, index in steps:
                    obj = field_value(obj, name) if obj else 0
                    if obj and index is not None:
                        items = elements(obj) or []
                        obj = items[index] if index < len(items) else 0
                card, controller = card_of(obj) if obj else (None, 0)
                if card in wanted and keep(card, controller):
                    wanted.discard(card)
            except Exception:
                continue
        if not wanted:
            return
        if due[0] != tuple(sorted(wanted)):
            due[:] = [tuple(sorted(wanted)), now, False]
            return
        if due[2] or now - due[1] < 1.0:
            return
        due[2] = True
        started = time.perf_counter()
        visited = set()

        queue = [(transition, (), 0)]  # breadth first: the nearest objects first, so the budget can't cut them off

        def walk(obj: int, steps: tuple, depth: int) -> None:
            c = self.mono.klass(obj)
            while c:
                for name, offset, static, code, _data in self.mono.fields(c):
                    if static or code not in (0x12, 0x1C, 0x1D, 0x15):  # class, object, array, generic
                        continue
                    # level-ups only (this search runs on nothing else): "opponent" is the game's word for the offer
                    # side there, and no other player is involved - owner 2026-11-25: "Yes, level-ups only"; every
                    # other blocked word stays unread
                    offer_side = not blocked(name.lower().replace("opponent", ""))
                    if blocked(name) and name not in ALLOWED_NAMES and not offer_side:
                        continue
                    value = m.ptr(obj + offset)
                    if not value or value in visited:
                        continue
                    visited.add(value)
                    try:
                        items = elements(value)
                        for i, item in enumerate(items if items is not None else [value]):
                            if not item:
                                continue
                            here = steps + ((name, i if items is not None else None),)
                            card, controller = card_of(item)
                            if card in wanted and keep(card, controller):  # a board card: placed from here on
                                paths.add(here)
                            if depth >= 4:
                                continue
                            if items is None:  # the object itself, its own fields next
                                queue.append((item, here, depth + 1))
                            elif item not in visited:  # an element of an array or list
                                visited.add(item)
                                queue.append((item, here, depth + 1))
                    except Exception:
                        continue
                c = self.mono.parent(c)

        try:
            while queue and time.perf_counter() - started < 0.3 and len(visited) < 8000:
                walk(*queue.pop(0))
        except Exception:  # a half-made object: the walk ends here this screen
            pass

    def _monster_board(self, tooltip: int, card: int) -> Tuple[Tuple[str, Optional[str], tuple], ...]:
        """The items on a right-clicked monster's board, while its view is on: (key, template guid, rect)."""
        read = self.memory.read
        template = self._get(card, "Template") if self.mono.name(self.mono.klass(card)) == MONSTER_CARD else 0
        combatant = self._get(template, "CombatantType") if template else 0
        if not combatant or self.mono.name(self.mono.klass(combatant)) != MONSTER:
            return ()
        view = self._get(tooltip, "_monsterBoardTooltip")
        if not view or not unity.shown(read, unity.transform_of(read, self._native(view))):
            return ()
        canvas = unity.canvas_size(read, self._native(self._get(tooltip, "_canvasForWorldBounds")))
        shown = self._get(view, "_activeCards")  # a List
        items, size = (self._get(shown, "_items"), self._get(shown, "_size") or 0) if shown else (0, 0)
        out = []
        for i in range(min(size, 20) if items else 0):
            item = self.memory.ptr(items + 0x20 + 8 * i)
            transform = unity.transform_of(read, self._native(item)) if item else 0
            rect = unity.ui_rect(read, transform, canvas) if transform and unity.shown(read, transform) else None
            data = self._get(item, "_clientCard") if rect else 0
            if data:
                out.append((f"monster:{i}", self._get(data, "TemplateId"), rect))
        return tuple(out)

    def _state_now(self) -> Optional[str]:
        """The screen's name read this moment (None if it isn't a RunState now), for gates that must never be stale."""
        state = self.memory.ptr(self.statics["<CurrentState>k__BackingField"])
        return self._get(state, "StateName") if state and self.mono.is_a(state, "RunState") else None

    def _offer_sockets(self, board: int, name: str) -> int:
        """One of OFFER_SOCKETS, past BLOCKED (see there); never called in a PvP fight."""
        c = self.mono.klass(board)
        while c:
            for n, offset, static, _code, _data in self.mono.fields(c):
                if n == name and not static:
                    return self.memory.ptr(board + offset)
            c = self.mono.parent(c)
        return 0

    def _follow(self, obj: int, path: Tuple[str, ...]) -> int:
        """The native object at the end of a chain of fields from obj (0 where one is unset)."""
        for name in path:
            obj = self._get(obj, name) if obj else 0
        return self._native(obj) if obj else 0

    def _tooltip_pieces(self, parent: int, inspecting: bool) -> Tuple[Tuple[float, float, float, float], ...]:
        """The visible pieces of the card tooltips showing now, as fractions of the game window: each box in
        TOOLTIP_BOXES / TOOLTIP_PARTS while Unity draws it, and the keyword box - the big one beside a right-clicked
        card, else the tray at the bottom left (each keeps its last rect while the other shows, so the right-click flag
        picks; matched 2026-10-14)."""
        read, out, notes = self.memory.read, [], []
        self.keyword_tray = None
        cstr = lambda a: self.memory.cstr(a, 64)  # noqa: E731
        for name in ("_cardTooltipController", "_secondaryCardTooltipController"):
            try:
                tip = self._get(parent, name)
                if not tip or not self._get(tip, "_currentCard"):
                    continue
                canvas = unity.canvas_size(read, self._native(self._get(tip, "_canvasForWorldBounds")))
                boxes = [(p, unity.object_transform(read, self._follow(tip, p))) for p in TOOLTIP_BOXES]
                boxes += [(p, unity.transform_of(read, self._follow(tip, p))) for p in TOOLTIP_PARTS]
                found = []
                for path, box in boxes:
                    if box and unity.shown(read, box):  # switched off: not drawn
                        out.append(unity.ui_rect(read, box, canvas))
                        # its GameObject's name only for the log - to check each field is the box it should be
                        found.append(f"{'.'.join(path)}={unity.name_of(read, box, cstr)}")
                legend = self._get(tip, "_legendTooltipComponent" if inspecting else "_legendTrayTooltipComponent")
                legend_transform = unity.transform_of(read, self._native(legend)) if legend else 0
                if legend_transform and unity.shown(read, legend_transform):
                    backgrounds = [c for c in unity.children(read, legend_transform)
                                   if unity.name_of(read, c, cstr) == "Background"]
                    out.append(unity.ui_rect(read, backgrounds[0] if backgrounds else legend_transform, canvas))
                    if not inspecting:  # the tray at the bottom left (BoardUI.keyword_tray)
                        self.keyword_tray = out[-1] or None
                # for the client's log file (2026-11-12: tooltips stopped fading padlocks on the owner's other PC)
                notes.append(f"{name}: canvas {canvas[0]:.0f}x{canvas[1]:.0f}, used {found}")
            except Exception as error:  # a tooltip still being built: the other one (and the board) still count
                notes.append(f"{name}: unreadable ({error!r})")
        self.tooltip_note = "; ".join(notes)
        return tuple(r for r in out if r)

    def close(self) -> None:
        if self.memory:
            self.memory.close()
        self.memory = None

    def _get(self, obj: int, name: str):
        """An instance field's value: a pointer for objects, a str for strings/guids, an int (or its enum name)."""
        offset, code, data = self.mono.field(self.mono.klass(obj), name)
        m = self.memory
        if code == 0x02:  # bool
            return (m.read(obj + offset, 1) or b"\0")[0] == 1
        if code == STRING:
            return m.mono_string(m.ptr(obj + offset))
        # An enum's name is taken by its position in the declaration. ⚠️ That's only right when its values count from
        # 0: ECardType does (Item, Skill, EventEncounter matched the screen), ECardSize doesn't (it read one size too
        # big, 2026-10-01), so sizes come from bazaar_data.json instead.
        if code == VALUETYPE and self.mono.name(self.mono.parent(data) or 0) == "Enum":
            names = self.enums.setdefault(data, self.mono.enum_names(data))
            value = m.i32(obj + offset)
            return names[value] if value is not None and 0 <= value < len(names) else None
        if code == VALUETYPE and self.mono.name(data) == "Guid":
            raw = m.read(obj + offset, 16)
            return str(uuid.UUID(bytes_le=raw)) if raw else None
        if code in (0x08, 0x09):  # int, uint
            return m.i32(obj + offset)
        return m.ptr(obj + offset)

    def _entities(self) -> Dict[str, int]:
        """Instance id -> card object, from Data.Entities (a Dictionary with 24-byte entries, K-mem3)."""
        m, entities = self.memory, self.memory.ptr(self.statics["Entities"])
        if not entities:
            return {}
        entries, count = self._get(entities, "_entries"), self._get(entities, "_count") or 0
        out = {}
        for i in range(min(count, 5000)):
            entry = entries + 0x20 + 24 * i
            key, value = m.ptr(entry + 8), m.ptr(entry + 16)
            if key and value:
                out[m.mono_string(key)] = value
        return out

    def snapshot(self) -> Snapshot:
        """What's on screen now. A failed read is "no screen" while it lasts under SNAPSHOT_GRACE: the game swaps its
        objects around a run's end and a reading can catch one half-made (2026-10-02, and the same class of bug as
        the input manager, 2026-10-14). Only a failure that lasts turns the reader off (a patch: attach's checks
        catch most of those first)."""
        if not self.memory:
            raise ReaderOff("not attached")
        try:
            snapshot = self._snapshot()
        except Exception as error:
            now = time.monotonic()
            self.failing_since = self.failing_since or now
            if now - self.failing_since < SNAPSHOT_GRACE:
                return Snapshot(None, None, ())
            if isinstance(error, ReaderOff):
                raise
            raise ReaderOff(f"unexpected memory layout ({error!r})")
        self.failing_since = 0.0
        return snapshot

    def _snapshot(self) -> Snapshot:
        m = self.memory
        state = m.ptr(self.statics["<CurrentState>k__BackingField"])
        # Not a RunState: the static was caught mid-change - once, right after a concede (2026-10-01), it pointed at
        # an object without StateName and the reader switched off for the session. That's no patch (attach checks the
        # static's type), so it's read as "no screen" and the next look tries again.
        if not state or not self.mono.is_a(state, "RunState"):
            return Snapshot(None, None, ())
        name = self._get(state, "StateName")
        # An unknown name ("0" for a moment at a run start, 2026-10-01; or a screen a patch added) is "no screen" too:
        # nothing gets padlocked there, nothing wrong is shown, and the next look tries again.
        if name is not None and name not in RUN_STATES:
            return Snapshot(None, None, ())
        encounter = self._get(state, "CurrentEncounterId")
        selection = self._get(state, "SelectionSet")
        ids: List[str] = []
        if selection:
            items, size = self._get(selection, "_items"), self._get(selection, "_size") or 0
            ids = [m.mono_string(m.ptr(items + 0x20 + 8 * i)) for i in range(min(size, 20))]
        offers, by_id = [], {}
        self.offers_now = (name, frozenset(ids))  # ui() places these cards (only these) off fights
        if ids:
            by_id = self._entities()
            for instance in ids:
                card = by_id.get(instance)
                if not card:
                    offers.append(Offer(instance, None, None))
                    continue
                offers.append(Offer(instance, self._get(card, "TemplateId"), self._get(card, "Type")))
        # Data.Entities is read once per snapshot (it was read twice: a few thousand reads each, and every snapshot
        # pauses the board reads - review 2026-11-12)
        return Snapshot(name, encounter, tuple(offers), *self._run_parts({obj: i for i, obj in by_id.items()}))

    def _run_parts(self, ids: Optional[Dict[int, str]] = None) -> tuple:
        """Your level, stash, losses, prestige, day, victories and board, or None/() for any that make no sense this
        time. They're read through the Run, which
        the game tears down and replaces around a run's end: 8 s after a concede (2026-10-02) Run.Player had no
        Attributes for a moment, and the reader switched off for the whole game session - no padlocks until the
        client restarted. So a failed read here never turns the reader off: the next look tries again. Losses is
        read on its own (with day and victories), so a patch that renames it never costs level or stash."""
        try:
            run = self.memory.ptr(self.statics["<Run>k__BackingField"])
            counts = tuple(self._get(run, name) if run else None for name in ("Losses", "Day", "Victories"))
        except Exception:
            counts = (None, None, None)
        losses, day, victories = counts
        try:
            ids = dict(ids or {})
            stash, board = self._container("Stash", ids), self._container("Hand", ids)
            return self._stat(LEVEL_STAT), stash, losses, self._stat(PRESTIGE_STAT), day, victories, board
        except Exception:
            return None, (), losses, None, day, victories, ()

    def _container(self, which: str, ids: Dict[int, str]) -> Tuple[Tuple[int, Optional[str], Optional[str]], ...]:
        """Your stash ("Stash") or board ("Hand", owner 2026-10-07: "we should be able to read the board"): its cards
        and the slot each starts in, from Run.Player.<which>.Container.Sockets (10 slots; a card fills one per slot it
        covers). Cards can sit in any slot and move freely (owner, 2026-10-01). Only your own cards are read. `ids`
        caches Data.Entities' instance ids for the reading (only read when a container isn't empty)."""
        m, run = self.memory, self.memory.ptr(self.statics["<Run>k__BackingField"])
        player = self._get(run, "Player") if run else 0
        box = self._get(player, which) if player else 0
        container = self._get(box, "Container") if box else 0
        sockets = self._get(container, "Sockets") if container else 0
        if not sockets:
            return ()
        out, seen = [], set()
        for slot in range(min(m.i32(sockets + 0x18) or 0, 10)):
            card = m.ptr(sockets + 0x20 + 8 * slot)
            if card and card not in seen:
                seen.add(card)
                if not ids:  # instance ids are the Entities keys
                    ids.update({obj: instance for instance, obj in self._entities().items()})
                out.append((slot, self._get(card, "TemplateId"), ids.get(card)))
        return tuple(out)

    def _stat(self, stat: int) -> Optional[int]:
        """One of your stats, from Run.Player.Attributes (a Dictionary of stat -> value with 16-byte entries, K-mem3)."""
        m, run = self.memory, self.memory.ptr(self.statics["<Run>k__BackingField"])
        player = self._get(run, "Player") if run else 0
        stats = self._get(player, "Attributes") if player else 0
        if not stats:
            return None
        entries, count = self._get(stats, "_entries"), self._get(stats, "_count") or 0
        for i in range(min(count, 200)):
            entry = entries + 0x20 + 16 * i
            if (m.i32(entry) or -1) >= 0 and m.i32(entry + 8) == stat:  # a used entry (hash code >= 0)
                return m.i32(entry + 12)
        return None
