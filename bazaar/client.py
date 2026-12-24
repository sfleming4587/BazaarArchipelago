"""
The Bazaar Archipelago client.

Watches The Bazaar's own Player.log (read-only) and turns what it sees into Archipelago checks. It also reads
what the shop is offering from the game's memory (read-only, see memreader.py and docs/MEMORY-READER.md) to put a
padlock on locked cards. It never modifies the game, talks to Tempo's servers or sends input to the game.
Locked heroes/cards and received DeathLinks are enforced by the player (honor system) with the client's help.
"""
import asyncio
import concurrent.futures
import dataclasses
import gc
import json
import os
import random
import sys
import time
from collections import Counter
from typing import Any, Dict, List, Optional, Set, Tuple

import Utils
from CommonClient import (ClientCommandProcessor, CommonContext, get_base_parser, gui_enabled, handle_url_arg,
                          logger, server_loop)
from MultiServer import mark_raw
from NetUtils import ClientStatus

from .data import (CARDS_BY_GUID, ENCOUNTER_OF, EVENT_NAMES, EVENTS, FIXED_SPAWNS, GAME_VERSION, HEROES,
                   MERCHANT_DATA, MONSTERS, OFFER_DATA, SHOP_CARDS, SOLD_DEALS, TIERS, hero_of_code)
from .deathlink_lines import deathlink_message
from .encounters import EVENT_KINDS, RARITY_STAGES, let_through, locked_events, rarity_bypasses
from .items import (COUNTED_IDS, ENCOUNTER_UNLOCKS, EVENT_RARITY_ID, GAME, GOOD_UNLOCK_IDS, HERO_ITEM_IDS,
                    LEGENDARY_ITEMS, LEVEL_UP_NAMES, LOCK_BYPASS_ID, PACKS_BY_ITEM, SELL_TRAP_ID, SLOT_DATA_VERSION, TRAP_SHIELD_ID,
                    UNLOCK_IDS,
                    hero_item, item_id_to_name, item_name_to_id, lock_items_by_hero, unlock_steps)
from .locations import (WINS_TO_WIN, day_location, hero_checks, hero_needs, location_name_to_id,
                        meets, monster_location, pvp_location, win_location)
from .logparser import (DEFAULT_LOG_PATH, PREV_LOG, HeroSelected, CardGained, CardSold, CardTransformed, DayReached,
                        EncounterEntered,
                        EncounterLeft, FightStarted, GameVersion, LogParser, LogTailer, MonsterFought, PvPFought,
                        RunEnded, RunStarted, UNKNOWN_HERO, UnrecognizedRun, log_session)
from .memreader import NeedsAdmin, NotReady, Reader, ReaderOff, Snapshot, game_pid
from .merchants import possible_stock
from .options import CreatedItems
from .overlay import FILE_ONLY
from .padlocks import Padlock
from .tracker import TrackedCheck, TrackedPack, hero_order

POLL_SECONDS = 0.1  # how often the game's log is looked at (a size check when nothing's new). Was 0.5 until owner
# 2026-10-15: the menu's hero panel took a moment to follow a hero pick (recorded: 0.5-0.75 s with the overlay's wait)
# where your own board and stash get padlocks: everywhere their art shows, fights included. Owner, 2026-11-09: "Unless
# its PVP ... meant that we dont see padlocks on the opposing players side. In every other scenario they are visible"
BOARD_PADLOCK_STATES = {"Encounter", "Choice", "LevelUp", "Loot", "Pedestal", "Combat", "PVPCombat"}
ITEM_SCREENS = ("Encounter", "LevelUp", "Loot")  # screens offering a row of items (shops, level-ups, loot)
MEMORY_SECONDS = 1 / 60  # how often the board's on-screen flags and card positions are read: about a game frame
# (owner 2026-10-15: padlocks lagged behind a dragged card at 0.06; 1/240 tried 2026-11-12: no visible change, CPU
# 50% -> 92% of a core - owner: "WAY too much cpu load")
SNAPSHOT_EVERY = 19  # ...and what's on offer, every this many of those (~0.3 s, as before)
NO_SCREEN_HOLD = 0.7  # a shop read that comes back "no screen" keeps the padlocks this long (about two reads): one
# torn read wiped every padlock until the next (2026-11-12, F2); a real screen change outlasts it
STATE_WRITER = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="bazaar state")  # save_state
GC_FREEZE_AFTER = 10  # seconds after start: the client window, overlay and data are built (freeze_startup_objects)
MEMORY_RETRY = (5, 30)  # seconds before trying the reader again: game not running yet / a check failed
# seconds the log waits for the reader's first look at the game before catching up: a run already going needs its
# hero from memory (Reader.run_hero). The game not running or still loading answers at once.
FIRST_LOOK_WAIT = 15
# Play modes outside Archipelago (owner, 2026-12-23: "Ranked is fine, it plays the same as the unranked version, NO
# TOURNAMENTS"): such a run is treated like no run at all. The game's EPlayMode names (read live 2026-12-23).
OUTSIDE_MODES = ("Tournament",)
STATE_FILE = "bazaar_client_state.json"

NOT_CONNECTED = ("NOT CONNECTED to your multiworld - click Connect at the top of the Bazaar Client (or type "
                 "/connect). Nothing you do in the game counts until then.")
WRONG_VERSION = ("THIS SEED WAS MADE WITH ANOTHER VERSION of The Bazaar apworld - install the version it was "
                 "generated with to play it.")
SCREEN_TITLES = {"LevelUp": "Level-up", "Loot": "Loot"}  # the Item Guide's title where there's no event name
# What the client goes by while it isn't connected to a seed (BazaarContext.setting): an empty seed - nothing locked,
# nothing counts. The memory reader keeps running then (padlocks, the menu, commands ask). Every key the world sends
# must be here (test_generation checks it), or a disconnected client would crash on it.
NOT_CONNECTED_SETTINGS = {"heroes": [], "starting_hero": "", "max_day": 15, "pvp_win_checks": False, "monster_tiers": {},
                 "heroes_required": 1, "lock_items": [], "expedition_ticket_unlocks": "progressive",
                 "sizeinator_unlock": "with_tiny_world_ticket", "death_link": False, "death_link_amnesty": 0,
                 "death_links_before_concede": 1, "death_links_same_run": False, "sell_trap_days": 2,
                 "logic": {"day_10": 0, "last_day": 0, "gold": 0, "diamond": 0, "legendary": 0}, "power_items": 0,
                 "death_link_on_concede": False, "encounter_locks": [], "event_rarity": 0,
                 "slot_data_version": SLOT_DATA_VERSION, "exempt_expeditions": True, "created_items": 0}

# Created items (owner, 2026-10-07; see docs/CREATED-ITEMS.md): cards the game makes for you - spawned by another card
# or transformed. Wink and The Cult are the only events whose cards are free under Special Cases ("to not totally
# brick your run"); every other event (Mandala...) follows the Locked rule there. The Cult is free under Locked too
# ("It should be treated as a special case to allow").
CULT = "bf1594cc-7f65-4236-b95f-ed2f521739de"
FREE_EVENTS = frozenset({"3e4c4f1a-fe5d-4e38-887a-08666ce36e71", CULT})  # Wink, The Cult
# Items whose spawns are free under Special Cases although they pick at random, by the owner's choice (2026-10-07:
# "only counting soda machine and vending machine since they have a limited pool of items"): item -> the lockable
# cards it can make. Their other drinks and snacks can't be locked.
MYSTERY_FLAVOR = "78eb19fd-4da4-45d5-b4cb-d669b50b6ed6"
OWNER_SPAWNS = {"16005305-bce3-4cae-8c90-8b6560def112": (MYSTERY_FLAVOR,),   # Soda Machine
                "7827d946-0204-4897-b3e4-bd7cec8e3979": (MYSTERY_FLAVOR,)}   # Vending Machine
FIGHT_SCREENS = ("Combat", "PVPCombat")
EVENT_SCREENS = {"Choice": "Choice", "Encounter": "Line", "LevelUp": "LevelUp"}  # screens offering events -> row key
MONSTER_CARD_KIND, PVP_CARD_KIND = "CombatEncounter", "PvpEncounter"  # card types on the choice screen (read live
# 2026-11-13: the end-of-day PvP card is "PvpEncounter", instance "pvp_...")
FORFEIT = "forfeit"  # the "Use Bypass" key of the kept-into-PvP line (held cards' buttons use their guids)
SPAWN_GRACE = 2.0  # seconds a card may sit on your board/stash before its "gained" log line; after that it was made
TRANSFORM_WAIT = 10.0  # seconds memory gets to show what a card transformed into; then it's allowed (can't tell)
UNDONE_AFTER = 3.0  # seconds after a fight transform's line before the old card back on your board means it was undone
SOLD_MEMORY = 10.0  # seconds a sold card still counts as the source of a fixed spawn (Temporary Shelter -> Scrap)


def trap_due(deadline: int) -> str:
    """When a Sell Trap's item must be gone: by the end of the day before its deadline, since that day's PvP fight
    is its last before the deadline and taking it in locks the run (owner, 2026-11-10: "At the start of day 3" ->
    "Before the end of day 2")."""
    return f"before the end of day {deadline - 1}"


def own_popup(item_id: int) -> bool:
    """Items announced by their own pop-up (UNLOCKED, a trap, a buff) rather than the generic ones."""
    return item_id in UNLOCK_IDS or item_id in COUNTED_IDS


def good_unlock(item_id: int) -> bool:
    """An unlock whose pop-up gets the rainbow (owner, 2026-11-11: "Pretty much everything except the
    traps/buffs/single card locks"): a hero, a card pack, Legendary Items, an Expedition Ticket, Event Rarity
    Progression - never a single card or one merchant/event (items.GOOD_UNLOCK_IDS)."""
    return item_id in GOOD_UNLOCK_IDS


def menu_hidden(snapshot: Optional[Snapshot]) -> bool:
    """The menu's hero panel stays hidden while the reader is off (nothing would say when the game's own screens
    cover the menu) and on a run's win/lose screen, which the log already counts as out of the run (owner,
    2026-10-02: it showed on both)."""
    return snapshot is None or snapshot.state in ("EndRunDefeat", "EndRunVictory")


def items_on_screen(snapshot: Optional[Snapshot]) -> Optional[tuple]:
    """The items offered on screen right now, left to right, as read from memory; None unless it's a row of items
    (ITEM_SCREENS) - e.g. a skill choice, or memory being off."""
    if not snapshot or snapshot.state not in ITEM_SCREENS or not snapshot.offers:
        return None
    if any(offer.kind != "Item" or offer.template is None for offer in snapshot.offers):
        return None
    return snapshot.offers


def event_screen(snapshot: Optional[Snapshot]) -> Optional[tuple]:
    """(screen, offers) when the screen is a choice of events: the hourly choice ("Choice-N"), an event's own
    options in a row ("Line-N") or a level-up's ("LevelUp-N", owner 2026-11-11: Shiny!); None otherwise (monsters,
    PvP, a row of items). Any count: the padlocks are placed from memory (owner, 2026-10-15). The key only tells a new
    row from the last one."""
    if not snapshot or snapshot.state not in EVENT_SCREENS or not snapshot.offers \
            or not any(o.kind in EVENT_KINDS for o in snapshot.offers):
        return None
    key = f"{EVENT_SCREENS[snapshot.state]}-{len(snapshot.offers)}"
    return key, snapshot.offers


def offers_at(snapshot: Optional[Snapshot], guid: str) -> Optional[tuple]:
    """The items on offer at this merchant/event (the one the log says you're at); None if memory can't say."""
    items = items_on_screen(snapshot)
    return items if items and snapshot.state == "Encounter" and snapshot.encounter == guid else None


def default_log_path() -> str:
    try:
        from . import BazaarWorld
        # an empty setting resolves to Archipelago's own folder, so only trust it if it names an actual file
        configured = str(BazaarWorld.settings.log_path or "")
        if os.path.isfile(configured):
            return configured
    except Exception:  # settings unavailable, e.g. host.yaml not writable
        pass
    return DEFAULT_LOG_PATH


def beep() -> None:
    try:
        import winsound
        winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
    except Exception:
        pass


class BazaarCommandProcessor(ClientCommandProcessor):
    ctx: "BazaarContext"

    def _cmd_status(self) -> bool:
        """Show your heroes, the current run and goal progress."""
        self.ctx.print_status()
        return True

    @mark_raw  # the whole text as typed: hero names can have spaces ("The Dragons")
    def _cmd_locked(self, hero: str = "") -> bool:
        """List cards that are still locked (and where they are, if you have a hint). E.g. /locked Vanessa"""
        hero = hero.strip()
        hints = self.ctx.locked_card_hints()
        names = sorted(CARDS_BY_GUID[g].name + f" ({CARDS_BY_GUID[g].hero})" + (f"  -> {hints[g]}" if g in hints else "")
                       for g in self.ctx.locked_guids()
                       if (not hero or CARDS_BY_GUID[g].hero.lower() == hero.lower()))
        self.output(f"{len(names)} locked card(s):" if names else "No locked cards.")
        for name in names:
            self.output(f"  {name}")
        return True

    def _cmd_where(self, *card: str) -> bool:
        """Where is a locked card? Only answers if you already got a hint for it through Archipelago."""
        wanted = " ".join(card).strip().lower()
        guid = next((g for g in self.ctx.locked_guids() if CARDS_BY_GUID[g].name.lower() == wanted),
                    None)
        if not guid:
            self.output("That isn't one of your locked cards (see /locked).")
            return False
        hint = self.ctx.locked_card_hints().get(guid)
        if hint:
            self.output(f"{CARDS_BY_GUID[guid].name}: {hint}")
            return True
        self.output(f"No hint for {CARDS_BY_GUID[guid].name} yet. Get one through Archipelago "
                    f"(e.g. !hint {self.ctx.unlock_item_for(guid)}) and it will show here and in /locked.")
        return False

    def _cmd_unblock(self, confirm: str = "") -> bool:
        ("Shows what's blocking your checks. If that's wrong because something broke, add \"confirm\" to lift every "
         "block for this run (locked cards held, Sell Traps, a DeathLink owed, a locked hero).")  # one line in /help
        reason = self.ctx.blocked_reason()
        if confirm.lower() != "confirm":
            self.output(f"Checks are blocked {reason}." if reason else "Nothing is blocking checks right now.")
            if reason:
                self.output("If this is wrong (something broke), type: /unblock confirm")
            return True
        if not reason:
            self.output("Nothing to clear.")
            return True
        self.ctx.clear_blocks()
        self.output("All blocks for this run were cleared by hand.")
        return True

    def _cmd_deathlink(self) -> bool:
        """Turn DeathLink on or off for this session (overrides your YAML until you close the client)."""
        if not self.ctx.slot_data:
            self.output("Connect first.")
            return False
        self.ctx.death_link_override = "DeathLink" not in self.ctx.tags
        Utils.async_start(self.ctx.update_death_link(self.ctx.death_link_override))
        self.output(f"DeathLink is now {'ON' if self.ctx.death_link_override else 'OFF'} until you close the client.")
        return True

    def _cmd_guide(self) -> bool:
        """Open or close the Item Guide: card pictures with filters (also the Item Guide button on the overlay)."""
        if not self.ctx.overlay or not self.ctx.overlay.available or not self.ctx.shop_guide:
            self.output("The Item Guide is off (--no-shop-guide) or the overlay can't open on this PC.")
            return False
        self.ctx.overlay.toggle_guide()
        return True

    def _cmd_tracker(self) -> bool:
        """Open the tracker, or bring it to the front if it's open (also the Tracker button on the overlay)."""
        if not self.ctx.overlay or not self.ctx.overlay.available:
            self.output("The tracker needs the overlay, which can't open on this PC.")
            return False
        self.ctx.overlay.show_tracker()
        return True

    @mark_raw  # the whole text as typed: Windows paths have backslashes and spaces (review 2026-09-30)
    def _cmd_logpath(self, path: str = "") -> bool:
        """Show or change the path of The Bazaar's Player.log."""
        path = path.strip().strip('"')
        if path and not os.path.isfile(path):
            self.output(f"No file at {path} - still watching {self.ctx.log_path}")
            return False
        if path:
            self.ctx.log_path = path
            self.ctx.restart_watcher = True
        self.output(f"Watching: {self.ctx.log_path}")
        return True


class BazaarContext(CommonContext):
    game = GAME
    items_handling = 0b111
    command_processor = BazaarCommandProcessor
    want_slot_data = True

    def __init__(self, server_address: Optional[str] = None, password: Optional[str] = None) -> None:
        super().__init__(server_address, password)
        self.slot_data: Dict[str, Any] = {}
        self.log_path = default_log_path()
        self.restart_watcher = False
        self.run: Dict[str, Any] = {}  # persisted: hero, day, counting, tainted, deathlink_owed
        self.defeats_since_death = 0
        self.deathlinks_received = 0  # toward death_links_before_concede, across runs; dodges don't count
        self.goal_sent = False
        self.refused = False  # the last seed connected to was made with another apworld version (see on_package)
        self.overlay = None
        self.shop_guide = True  # the picture window next to the game; --no-shop-guide turns it off
        self.notices_shown: Set[str] = set()  # patch warnings are shown once per session
        self.traps_seen = 0
        self.bypasses_used = 0  # Lock Bypasses spent; the rest of those received are ready
        self.shields_used = 0  # Trap Shields spent
        self.watched: Dict[str, Any] = {}  # {"log": game session, "runs": runs of that log already seen}
        # {"log": game session, "events": how many of its events were handled}: a reconnect carries on from here
        # instead of judging the run again with today's unlocks (review 2026-09-30)
        self.position: Dict[str, Any] = {}
        self.caught_up = False  # the log has been read up to now since connecting: received Sell Traps can start
        self.deathlink_shown: Optional[str] = None  # the DEATHLINK notice's text on the overlay now
        self.death_link_override: Optional[bool] = None  # /deathlink's choice for this session, over the YAML's
        self.quiet = False  # replaying runs that ended while the client wasn't watching: no alerts, no DeathLinks
        self.encounter: Optional[EncounterEntered] = None  # the merchant or event you're at, if any
        self.memory: Optional[Snapshot] = None  # what memory says is on screen now; None while the reader is off
        # the rows the padlocks are laid out on, by screen: ((instance id, size), ...). Bought cards leave a gap - the
        # others don't move (user, 2026-10-01) - so a row is only replaced when new cards come in, not when another
        # screen (a level-up mid-shop) comes and goes
        self.padlock_rows: Dict[str, tuple] = {}
        self.on_menu = False  # the game is on its main menu (memreader.board_open; see handle_on_menu)
        self.board_open: Optional[bool] = None  # memreader.board_open: a run's board is up, None if unreadable
        self.board_ui = None  # memreader.BoardUI: hover/drag/stash/dialog/reveal, None if unreadable
        self.rules_cache: Dict[tuple, tuple] = {}  # hero_rules
        self.received_count: Tuple[tuple, Counter] = ((), Counter())  # received_counts
        self.no_screen_since = 0.0  # when memory's shop reads started saying "no screen" (0: they don't; NO_SCREEN_HOLD)
        self.padlocks_held = False  # a padlock refresh is waiting out a "no screen" read
        self.hero_prefs = None  # memreader.HeroPrefs: Random on/off and its exclusions, None if unreadable
        self.menu_layers: Optional[int] = None  # the game's own screens open on the menu (memreader.menu_layers)
        self.menu_hero: Optional[str] = None  # hero picked on the hero-select screen, while not in a run
        self.reader: Optional[Reader] = None  # watch_memory's reader (None: not started, e.g. not on Windows)
        self.first_look = asyncio.Event()  # watch_memory's first try at the game is over (FIRST_LOOK_WAIT)
        self.room_seed = ""  # CommonClient never sets seed_name, so the saved state is keyed on this instead
        self.log_session: Optional[str] = None  # which game session the log being read is from (see log_session)
        # created items (judge_created): what transforms became comes from memory; cards with no log line are spawns
        self.pending_transforms: Dict[str, float] = {}  # new instance -> when the log said so
        self.unexplained: Dict[str, tuple] = {}  # instance with no log line yet -> (first seen, event you were in)
        # your board + stash as memory last read them (instance -> template), None while it can't (reader off, a fight):
        # a Sell Trap only picks what's proven held (owner, 2026-11-30)
        self.board_read: Optional[Dict[str, str]] = None
        self.trap_missing: Dict[str, float] = {}  # a trap's item memory stopped seeing -> since when
        self.trap_waiting = False  # a received Sell Trap waits for a board read (said once)
        self.fight_transforms: Dict[str, tuple] = {}  # new instance -> (old instance, when): kept or undone? (memory)
        self.recent_sold: list = []  # (when, guid): a fixed spawn's source may already be sold (Temporary Shelter)
        self.sold_rewards: list = []  # [when, cards still to explain] for each sale that hands out rewards (sold_reward)
        self.adopted = False  # cards already there at memory's first look (client start, new run) aren't judged
        self.current_event: Optional[str] = None  # any merchant/event you're in (self.encounter: item-giving ones)

    # --- connection ---------------------------------------------------------------------------------------------

    async def server_auth(self, password_requested: bool = False) -> None:
        if password_requested and not self.password:
            await super().server_auth(password_requested)
        await self.get_username()
        await self.send_connect()

    def on_package(self, cmd: str, args: dict) -> None:
        if cmd == "RoomInfo":
            self.room_seed = args.get("seed_name", "")
        elif cmd == "Connected":
            slot_data = args.get("slot_data") or {}
            self.refused = slot_data.get("slot_data_version") != SLOT_DATA_VERSION
            if self.refused:  # owner 2026-11-11: no old-seed support
                self.update_status()  # the overlay says why, not just "not connected"
                logger.error("This seed was made with a different version of The Bazaar apworld than this client. "
                             "Install the apworld version the seed was generated with, then connect again.")
                Utils.async_start(self.disconnect())
                return
            self.slot_data = slot_data
            self.load_state()
            self.update_status()  # the "not connected" warning goes
            on = self.setting("death_link") if self.death_link_override is None else self.death_link_override
            Utils.async_start(self.update_death_link(bool(on)))
            self.set_notify(self.sent_key())  # its Retrieved reply checks the goal: a win sent from another computer
            if self.locations_checked:  # sent while the connection was down: CommonClient resends them, and so do we
                Utils.async_start(self.store_sent(self.locations_checked))
            logger.info(f"Watching {self.log_path}", extra=FILE_ONLY)
        elif not self.slot_data:  # a seed this client refused (see Connected): nothing of it is used
            return
        elif cmd == "ReceivedItems":
            for position, item in enumerate(args["items"]):
                name = self.item_names.lookup_in_game(item.item)
                if item.item in UNLOCK_IDS:
                    logger.info(f"Unlocked: {name}", extra=FILE_ONLY)
                    if self.overlay and args.get("index", 0) > 0:  # index 0 = the full list resent on connect
                        # what this copy unlocked (progressive Expedition Tickets: the next ticket)
                        copy = sum(i.item == item.item for i in self.items_received[:args["index"] + position])
                        steps = self.unlock_steps().get(item.item, ())
                        cards = self.item_pictures(item.item, copy)
                        what = HERO_ITEM_IDS.get(item.item, name)
                        # a later copy that unlocks nothing new (Plentiful Items, owner 2026-11-10) says so; Event
                        # Rarity Progression's extra copies are Lock Bypasses, never spares
                        spare = bool(copy) and copy >= len(steps) and item.item != EVENT_RARITY_ID
                        if spare:
                            what += " (spare copy)"
                            if len(steps) != 1:  # still show what it is; a spare progressive ticket shows nothing
                                cards = ()
                        self.overlay.toast(f"{self.got(item.player)}: {what}{self.sender(item.player)}", cards=cards,
                                           good=good_unlock(item.item) and not spare)  # a spare: no rainbow
                elif item.item == TRAP_SHIELD_ID and args.get("index", 0) > 0:
                    self.event("Trap Shield received: it blocks the next trap you receive.")
                    self.toast(f"{self.got(item.player)} a TRAP SHIELD{self.sender(item.player)}!",
                               cards=self.item_pictures(TRAP_SHIELD_ID), buff=True)
                elif item.item == LOCK_BYPASS_ID and args.get("index", 0) > 0:
                    self.event("Lock Bypass received: use it on a locked card you're holding (the button next to it), or on "
                       "a locked merchant or event before you pick it (the button under its padlock).")
                    self.toast(f"{self.got(item.player)} a LOCK BYPASS{self.sender(item.player)}! Use it on a locked "
                               f"card you're holding.", cards=self.item_pictures(LOCK_BYPASS_ID), buff=True)
            self.refresh_held()
            self.refresh_padlocks()  # an unlock takes its padlock and Item Guide entry away at once, on any screen
            self.receive_traps()
            self.update_status()
        elif cmd == "RoomUpdate" and "checked_locations" in args:
            self.update_status()
        elif self.slot_data and (cmd == "Retrieved" and self.sent_key() in args["keys"]
                                 or cmd == "SetReply" and args["key"] == self.sent_key()):
            self.check_goal()
            self.update_status()

    def on_print_json(self, args: dict) -> None:
        super().on_print_json(args)
        if self.overlay and args.get("type") == "ItemSend" and args["item"].player == self.slot:
            # one of your checks found an item: say what and for whom (unlocks you get yourself already pop up
            # as UNLOCKED, and Sell Traps have their own pop-up)
            item, receiver = args["item"], args["receiving"]
            name = self.item_names.lookup_in_slot(item.item, receiver)
            if receiver != self.slot:
                self.overlay.toast(f"SENT: {name} to {self.who(receiver)}")
            elif not own_popup(item.item):
                self.overlay.toast(f"FOUND: {name}", cards=self.item_pictures(item.item))
        elif self.overlay and args.get("type") == "ItemSend" and args["receiving"] == self.slot:
            # someone else found something for you; unlocks and Sell Traps have their own pop-ups
            item = args["item"]
            name = self.item_names.lookup_in_slot(item.item, self.slot)
            if not own_popup(item.item):
                self.overlay.toast(f"RECEIVED: {name}{self.sender(item.player)}", cards=self.item_pictures(item.item))

    def got(self, slot: int) -> str:
        """FOUND for an item from your own world, RECEIVED from anyone else's (owner, 2026-10-02)."""
        return "FOUND" if slot == self.slot else "RECEIVED"

    def sender(self, slot: int) -> str:
        """ from <player> for an item from another world; nothing for your own (owner, 2026-10-02)."""
        return "" if slot == self.slot else f" from {self.who(slot)}"

    def who(self, slot: int) -> str:
        """The other side of an item, from Archipelago's player list, for the pop-ups."""
        return "your own world" if slot == self.slot else self.player_names.get(slot, "another player")

    def reset_server_state(self) -> None:
        """Also on an unexpected drop: without slot_data the log watcher pauses (no unlocks are known while
        disconnected, so nothing could be judged), then replays the log once connected again."""
        super().reset_server_state()
        self.slot_data = {}
        self.caught_up = False
        self.update_status()  # the "not connected" warning

    async def disconnect(self, allow_autoreconnect: bool = False) -> None:
        # a different room may follow: nothing from this one (checks, goal, the hero on the menu) may leak into it
        self.locations_checked = set()
        self.goal_sent = self.finished_game = False
        self.menu_hero = None
        await super().disconnect(allow_autoreconnect)

    def make_gui(self):
        ui = super().make_gui()
        ui.base_title = "Archipelago The Bazaar Client"

        class BazaarManager(ui):
            def on_start(self) -> None:
                super().on_start()
                from kivy.clock import Clock
                Clock.schedule_once(lambda _dt: bring_to_front(), 0)
        return BazaarManager

    # --- persistence --------------------------------------------------------------------------------------------

    def state_key(self) -> str:
        return f"{self.room_seed}:{self.slot}"

    @staticmethod
    def flush_state() -> None:
        """Every save made so far is on disk (STATE_WRITER runs them in order)."""
        STATE_WRITER.submit(lambda: None).result()

    def load_state(self) -> None:
        self.flush_state()
        try:
            with open(Utils.user_path(STATE_FILE), encoding="utf-8") as f:
                saved = json.load(f).get(self.state_key(), {})
        except (FileNotFoundError, ValueError):
            saved = {}
        self.run = saved.get("run", {})
        self.defeats_since_death = saved.get("defeats_since_death", 0)
        self.deathlinks_received = saved.get("deathlinks_received", 0)
        self.traps_seen = saved.get("traps_seen", 0)  # Sell Traps already handled (items_received is resent)
        self.shields_used = saved.get("shields_used", 0)
        self.bypasses_used = saved.get("bypasses_used", 0)
        self.position = saved.get("position", {})
        self.watched = saved.get("watched", {})

    def save_state(self) -> None:
        """This seed's state as it is now, written by STATE_WRITER (one save at a time, in order): the write - read,
        merge, replace - took ~16 ms on the client's loop after every batch of log lines (measured 2026-11-12)."""
        entry = json.dumps({"run": self.run, "defeats_since_death": self.defeats_since_death,
                            "deathlinks_received": self.deathlinks_received, "traps_seen": self.traps_seen,
                            "bypasses_used": self.bypasses_used, "shields_used": self.shields_used,
                            "watched": self.watched, "position": self.position})  # a copy, taken now
        STATE_WRITER.submit(write_state, Utils.user_path(STATE_FILE), self.state_key(), entry)

    # --- unlocks ------------------------------------------------------------------------------------------------

    def received_ids(self) -> Set[int]:
        return {item.item for item in self.items_received}

    def hero_unlocked(self, hero: str) -> bool:
        return item_name_to_id.get(hero_item(hero)) in self.received_ids()

    def unlock_steps(self) -> Dict[int, tuple]:
        """This seed's item id -> what each copy unlocks (items.unlock_steps; progressive Expedition Tickets)."""
        return unlock_steps(self.setting("expedition_ticket_unlocks"), self.setting("sizeinator_unlock"))

    def item_pictures(self, item_id: int, copy: int = 0) -> tuple:
        """The pictures a pop-up about this item shows, by key (overlay.Toast.cards) - all of them (owner,
        2026-11-12: "show ALL the card arts that were unlocked"): a hero's card; a merchant's, event's or level-up's
        own; the cards this copy of a card, pack or group unlocks; for Event Rarity Progression the events of the
        rarity this copy unlocks (a copy past them is a Lock Bypass); anything else, the item's symbol."""
        if item_id in HERO_ITEM_IDS:
            return (f"hero:{HERO_ITEM_IDS[item_id]}",)
        if item_id in ENCOUNTER_UNLOCKS:  # its templates share one picture: once, in its lowest rarity's frame
            guids = ENCOUNTER_UNLOCKS[item_id]  # (owner 2026-11-13: "Once, lowest rarity"; was once per rarity)
            tiers = {EVENTS[g]["tier"] for g in guids if g in EVENTS and not EVENTS[g]["level_up"]}
            return tuple(f"{min(guids)}@{tier}" for tier in TIERS if tier in tiers)[:1] or (min(guids),)
        if item_id == EVENT_RARITY_ID:
            if copy >= len(RARITY_STAGES):
                return self.item_pictures(LOCK_BYPASS_ID)
            tier, exempt = RARITY_STAGES[copy], self.setting("exempt_expeditions")
            events = {guid for guid, e in EVENTS.items() if e["tier"] == tier and not e["level_up"]
                      and not (exempt and e["expedition"])}
            return tuple(f"{guid}@{tier}" for guid in sorted(
                (min(guids) for item, guids in ENCOUNTER_UNLOCKS.items() if guids & events), key=self.event_name))
        steps = self.unlock_steps().get(item_id, ())
        if steps:
            return tuple(self.framed(g) for g in sorted(steps[copy] if copy < len(steps) else steps[0],
                                                       key=lambda g: CARDS_BY_GUID[g].name if g in CARDS_BY_GUID else g))
        return (f"item-{item_id}",)

    @staticmethod
    def framed(guid: str) -> str:
        """A card's or merchant's/event's pop-up picture in its rarity's frame (owner, 2026-11-13); anything else as
        it is. One template: its own rarity."""
        if guid in CARDS_BY_GUID:
            return f"{guid}@{CARDS_BY_GUID[guid].tier}"
        tier = EVENTS[guid]["tier"] if guid in EVENTS and not EVENTS[guid]["level_up"] else None
        return f"{guid}@{tier}" if tier else guid

    def still_locked(self) -> Dict[int, Set[str]]:
        """This seed's lock items -> the cards each still keeps locked, after the copies of it you've received."""
        received = Counter(item.item for item in self.items_received)
        steps = self.unlock_steps()
        return {item_id: set().union(*steps.get(item_id, ())[received[item_id]:])
                for item_id in self.setting("lock_items")}

    def locked_behind(self, guid: Optional[str]) -> Optional[str]:
        """The right-click view's "Locked behind" item for a card (owner, 2026-11-10); None if it isn't locked.
        Every one, the card's own unlock included (owner, 2026-11-12: "I want EVERY 'Locked behind: {item}' available
        even for single card/event unlocks"; was 2026-11-11: never "this card")."""
        if guid not in self.locked_guids():
            return None
        item_id = next((i for i, guids in self.still_locked().items() if guid in guids), None)
        return None if item_id is None else self.item_names.lookup_in_game(item_id)

    def event_locked_behind(self, guid: str) -> str:
        """The same for a merchant/event: its own unlock while that's what's missing (owner, 2026-11-12: every one,
        single unlocks included), else Event Rarity Progression (its rarity is what keeps it locked,
        encounters.locked_events)."""
        received = self.received_ids()
        for item_id in self.setting("encounter_locks"):  # the seed's merchant/event lock items
            if item_id not in received and guid in ENCOUNTER_UNLOCKS.get(item_id, ()):
                return self.item_names.lookup_in_game(item_id)
        return item_id_to_name[EVENT_RARITY_ID]

    def unlock_item_for(self, guid: str) -> str:
        """The name of the item (card, pack or group) in this seed that unlocks a locked card."""
        for item_id, guids in self.still_locked().items():
            if guid in guids:
                return self.item_names.lookup_in_game(item_id)
        return CARDS_BY_GUID[guid].name

    def locked_card_hints(self) -> Dict[str, str]:
        """Locked card guid -> "Player's location" for every hint you have that hasn't been found yet."""
        found: Dict[str, str] = {}
        for hint in self.stored_data.get(f"_read_hints_{self.team}_{self.slot}") or []:
            if hint.get("receiving_player") != self.slot or hint.get("found"):
                continue
            guids = set().union(*self.unlock_steps().get(hint.get("item"), ()))
            if not guids:
                continue
            finder = hint.get("finding_player")
            where = f"{self.player_names.get(finder, 'someone')}'s " \
                    f"{self.location_names.lookup_in_slot(hint.get('location'), finder)}"
            for guid in guids:
                found.setdefault(guid, where)
        return found

    def locked_guids(self) -> Set[str]:
        return set().union(*self.still_locked().values())

    def bypasses_ready(self) -> int:
        """Lock Bypasses received, plus Event Rarity Progression copies past its two stages, minus those spent."""
        return sum(item.item == LOCK_BYPASS_ID for item in self.items_received) \
            + rarity_bypasses(self.rarity_received()) - self.bypasses_used

    def rarity_received(self) -> int:
        return sum(item.item == EVENT_RARITY_ID for item in self.items_received)

    def locked_event_guids(self) -> Set[str]:
        """Merchant/event templates locked right now (see docs/ENCOUNTER-LOCKS.md)."""
        return locked_events(self.setting("encounter_locks"), self.received_ids(), self.setting("event_rarity"),
                             self.rarity_received(), bool(self.setting("exempt_expeditions")))

    def run_locked_events(self) -> Set[str]:
        """...minus those this run may use anyway: bypassed, or let through by an all-locked choice screen."""
        return self.locked_event_guids() - set(self.run.get("bypassed_events", [])) \
            - set(self.run.get("let_through", []))

    def event_name(self, guid: str) -> str:
        known = EVENTS.get(guid) or OFFER_DATA.get(guid)  # a level-up event (Shiny!) is an offer, not a map event
        # ...or a lockable level-up's version that hands out no items (5 of Surprise Me's 24: skills only)
        return known["name"] if known else LEVEL_UP_NAMES.get(guid, "that event")

    def use_bypass(self, guid: str) -> None:
        """The "Use Bypass" button next to a locked card you're holding: that card (its copies and upgrades too) is
        allowed for the rest of the run, using up one Lock Bypass. The only way a bypass is spent, and only on a card
        that's blocking checks (user, 2026-09-30) - never automatically, so one isn't lost on a card you didn't
        realise was locked. Checked again here: the button may be a moment behind."""
        if self.run.get("active") and self.bypasses_ready() > 0 and guid == FORFEIT and self.run.get("forfeit") \
                and not self.run["forfeit"].get("trap"):
            # one bypass brings the run back: the cards kept into the fight are allowed for the rest of it, and the
            # checks refused meanwhile go out once nothing else blocks them (owner, 2026-11-09)
            self.bypasses_used += 1
            kept = self.run.pop("forfeit")
            self.run.setdefault("bypassed", []).extend(g for g in kept["cards"] if g not in self.run["bypassed"])
            self.event(f"Lock Bypass used: this run counts again ({', '.join(kept['names'])} allowed).")
            self.toast("LOCK BYPASS USED: this run counts again", cards=self.item_pictures(LOCK_BYPASS_ID),
                       buff=True)
            self.refresh_held()
            self.refresh_padlocks()
            self.update_status()
            return
        # a locked event: gone into already (blocking checks), or still on the choice screen - the button under its
        # padlock (owner 2026-11-30: "before you even click on the event"); either way allowed for the rest of the run
        if self.run.get("active") and self.bypasses_ready() > 0 and (guid in self.run.get("event_blocks", [])
                                                                      or guid in self.run_locked_events()):
            self.bypasses_used += 1
            if guid in self.run.get("event_blocks", []):
                self.run["event_blocks"].remove(guid)
            self.run.setdefault("bypassed_events", []).append(guid)
            self.event(f"Lock Bypass used: {self.event_name(guid)} is allowed for the rest of this run.")
            self.toast(f"LOCK BYPASS USED: {self.event_name(guid)} is allowed for this run",
                       cards=self.item_pictures(LOCK_BYPASS_ID) + (self.framed(guid),), buff=True)
            self.refresh_held()
            self.refresh_padlocks()  # its padlock and button go
            self.update_status()
            self.save_state()
            return
        if not self.run.get("active") or self.bypasses_ready() <= 0 or guid not in self.run.get("held", {}).values():
            self.event("That Lock Bypass doesn't apply any more (no bypass ready, or the card isn't held).")
            return
        self.bypasses_used += 1
        self.run.setdefault("bypassed", []).append(guid)
        self.event(f"Lock Bypass used: {self.held_text(guid)} is allowed for the rest of this run.")
        self.toast(f"LOCK BYPASS USED: {CARDS_BY_GUID[guid].name} is yours for this run",
                   cards=self.item_pictures(LOCK_BYPASS_ID) + (self.framed(guid),), buff=True)
        self.refresh_held()  # every copy of it you hold stops blocking checks
        self.refresh_padlocks()  # ...and the Item Guide shows it as allowed now
        self.update_status()

    def run_locked_guids(self) -> Set[str]:
        """Cards you may not hold in this run: the locked ones, minus those a Lock Bypass allowed for this run."""
        return self.locked_guids() - set(self.run.get("bypassed", []))

    # --- game events --------------------------------------------------------------------------------------------

    def resumes(self, event: RunStarted) -> bool:
        """Is this run start the run we were tracking, carried on? The log has no run ids, so: in the same game
        session it must be the same run of the log; after a game restart it must be the new log's first run, and
        only if the previous session's log shows that run was left unfinished (the game resumes an unfinished
        run - you can't start another until it's over)."""
        saved = self.run
        # A hero nobody named (the log no longer says, and memory only knows the run going on: a run that's over
        # arrives Unknown) is no different hero - review 2026-12-23: a tracked run resumed and finished while the
        # client was closed lost its checks. Only a named, different hero says it's another run.
        other_hero = event.hero not in (saved.get("hero"), UNKNOWN_HERO)
        if not (saved.get("active") or saved.get("before_seed")) or other_hero or not self.log_session:
            return False
        if saved.get("log") == self.log_session:
            return saved.get("run_index") == event.index
        return event.index == 0 and run_left_open(os.path.join(os.path.dirname(self.log_path), PREV_LOG), saved)

    def with_run_facts(self, event: RunStarted) -> RunStarted:
        """The start of the run going on now, with its hero and play mode as the game's memory says (Reader.run_hero,
        run_mode): the log stopped naming the hero in patch 1.0.13638 and never said the mode. What the log said
        stays when memory can't tell. Only for the run going on now: memory knows nothing of runs that are over."""
        code, mode = (self.reader.run_hero(), self.reader.run_mode()) if self.reader else (None, None)
        if code or mode:
            logger.info(f"Run from memory: hero {code}, mode {mode}", extra=FILE_ONLY)
        return dataclasses.replace(event, hero=hero_of_code(code) if code else event.hero, mode=mode or event.mode)

    def handle_run_started(self, event: RunStarted) -> None:
        if self.resumes(event):
            if self.run["log"] != self.log_session:  # a restarted game: the new log counts days from 1 again
                self.run.update(log=self.log_session, run_index=event.index, day_offset=self.run["day"] - 1,
                                resync=True)  # the game may have moved on while it was closed: memory says
                self.watched = {"log": self.log_session, "runs": event.index + 1}
            if not self.run.get("active"):  # the run from before this seed, resumed
                self.wake_before_seed()
                return
            self.event(f"Resumed your {self.run['hero']} run on day {self.run['day']}.")
            return
        if self.run.get("active"):
            self.event(f"Your previous {self.run['hero']} run ended while the client wasn't watching.")
        # the game builds a new main menu after every run: the hero on it comes again from the new one (handle_menu_hero)
        self.menu_hero = None
        if event.mode in OUTSIDE_MODES:  # like no run at all: every handler waits for an active one
            self.event(f"A {event.mode} run: it's outside Archipelago, so nothing in it counts (no checks, no "
                       f"DeathLink, no locks).")
            self.watched = {"log": self.log_session, "runs": event.index + 1}
            self.run = {"active": False, "hero": event.hero, "mode": event.mode, "log": self.log_session,
                        "run_index": event.index, "day_offset": 0}
            self.update_status()
            self.update_block_banner()
            return
        counting = self.judge_hero(event.hero)
        # "legal" = a hero you're allowed to play. Only legal runs send DeathLinks when lost; losing a
        # run you were told to concede shouldn't kill your friends.
        # A new run is a clean slate: nothing from an earlier run (held cards, DeathLink, PvP questions) carries over.
        self.watched = {"log": self.log_session, "runs": event.index + 1}
        if self.setting("death_links_same_run"):
            self.deathlinks_received = 0
        self.pending_transforms, self.unexplained, self.recent_sold, self.adopted = {}, {}, [], False
        self.sold_rewards = []
        self.fight_transforms = {}
        self.run = {"active": True, "hero": event.hero, "day": 1, "counting": counting, "legal": counting,
                    "deathlink_owed": False, "held": {}, "inventory": {}, "traps": [],
                    "log": self.log_session, "run_index": event.index, "day_offset": 0}
        self.refresh_held()
        self.update_status()
        self.check_choice_screen(self.memory)  # the run's first choice can be in memory before the log starts it

    def judge_hero(self, hero: str) -> bool:
        """Does a run with this hero count? Says so (blocked: not in the seed, or locked - concede)."""
        if hero == UNKNOWN_HERO:
            self.notice("hero:?", "The client couldn't tell which hero this run is with, so it doesn't count yet.")
        elif hero not in HEROES:
            self.notice(f"hero:{hero}", f"{hero} is newer than this apworld, so it isn't part of this seed.")
        if hero not in self.setting("heroes"):
            self.event(f"CHECKS ARE BLOCKED: {hero} isn't part of this multiworld.", warning=True)
            return False
        if not self.hero_unlocked(hero):
            self.event(f"CHECKS ARE BLOCKED: {hero} IS LOCKED. Concede this run.", warning=True)
            self.beep()
            return False
        self.event(f"Started a run with {hero}. Good luck!")
        return True

    def adopt_run_hero(self, code: Optional[str]) -> None:
        """A run that started with its hero Unknown (memory wasn't ready: the game still loading, the reader late)
        gets it as soon as memory names it, judged like any run start (review 2026-12-23: it stayed Unknown, every
        check blocked, for the whole run). What happened before that moment wasn't counted."""
        if not code or not self.run.get("active") or self.run.get("hero") != UNKNOWN_HERO:
            return
        hero = hero_of_code(code)
        logger.info(f"Run hero from memory, late: {code}", extra=FILE_ONLY)
        counting = self.judge_hero(hero)
        self.run.update(hero=hero, counting=counting, legal=counting)
        self.refresh_held()
        self.update_status()
        self.update_block_banner()
        self.save_state()

    def wake_before_seed(self) -> None:
        """The run that started before this seed's first connection is being played (resumed, or its log moved on):
        it never counts, so now it needs conceding. Not before: no warning while there's no active run (owner,
        2026-10-15). Never a DeathLink."""
        self.run.update(active=True, counting=False, legal=False, held={}, inventory={}, traps=[],
                        deathlink_owed=False, concede_reason="- THIS RUN STARTED BEFORE THIS SEED: CONCEDE IT")
        self.event(f"This {self.run['hero']} run started before this seed was connected, so it can't count. Concede "
                   f"it and start a new one; no DeathLink will be sent.", warning=True)
        self.beep()
        self.save_state()
        self.update_status()
        self.update_block_banner()

    async def handle_day(self, event: DayReached) -> None:
        if not self.run.get("active"):
            return
        # send the day's own check before moving the day on, so a Sell Trap due today doesn't block reaching it
        if event.day <= self.setting("max_day"):
            await self.send_run_checks([day_location(self.run["hero"], event.day)])
        self.run["day"] = event.day
        self.save_state()
        self.update_status()
        if any(t["deadline"] == event.day for t in self.run.get("traps", [])):
            self.beep()
        if self.run.get("traps"):  # also a deadline passed while the client was off (the day jumped past it)
            self.update_block_banner()

    def held_text(self, guid: str) -> str:
        return f"{CARDS_BY_GUID[guid].name} ({CARDS_BY_GUID[guid].hero})"

    def refresh_held(self) -> None:
        """Drop held cards that got unlocked in the meantime, then update the overlay and save."""
        held = self.run.get("held", {})
        locked, events = self.run_locked_guids(), self.run_locked_events()
        shops = self.run.get("held_at", {})  # instance -> the locked merchant it was taken at
        for instance, guid in list(held.items()):
            from_locked_shop = shops.get(instance) in events and guid not in self.run.get("bypassed", [])
            if guid not in locked and not from_locked_shop:
                del held[instance]
                shops.pop(instance, None)
                self.event(f"{CARDS_BY_GUID[guid].name} is unlocked now, you can keep it.")
        blocks = self.run.get("event_blocks", [])
        for guid in list(blocks):
            if guid not in events:
                blocks.remove(guid)
                self.event(f"{self.event_name(guid)} is unlocked now.")
        self.update_block_banner()
        self.send_withheld()
        self.refresh_padlocks()  # the padlocks on your cards are the held ones (to_sell)
        if self.run:
            self.save_state()

    def send_withheld(self) -> None:
        """Checks refused while the run was kept into a PvP fight go out once a Lock Bypass brought it back and nothing
        else blocks them (owner, 2026-11-09: "Lock bypass will re-unlock the run and send the checks that were
        missed")."""
        if self.run.get("withheld") and self.run.get("active") and not self.run.get("forfeit") \
                and not self.blocked_reason():
            names, self.run["withheld"] = self.run["withheld"], []
            self.event(f"Sending the checks held back: {', '.join(names)}")
            Utils.async_start(self.send_checks(names))

    def receive_traps(self) -> None:
        """Start every Sell Trap received since last time (the server resends all items on connect). Not before the
        log is read up to now: a trap that arrived while disconnected gets today's day and today's items."""
        if not self.caught_up:
            return
        traps = [item for item in self.items_received if item.item == SELL_TRAP_ID]
        while self.traps_seen < len(traps):
            if self.run.get("active") and self.board_read is None:  # wait for proof of what you hold (owner 2026-11-30)
                if not self.trap_waiting:
                    self.trap_waiting = True
                    self.event("A Sell Trap arrived: it lands as soon as your board and stash can be read.")
                break
            self.trap_waiting = False
            self.traps_seen += 1
            sender = self.sender(traps[self.traps_seen - 1].player)
            if self.shields_ready() and self.trap_choices():  # a trap that would miss anyway keeps the shield
                self.shields_used += 1
                self.event(f"Trap Shield blocked a Sell Trap{sender}.")
                self.toast(f"TRAP SHIELD blocked a Sell Trap{sender}!", cards=self.item_pictures(TRAP_SHIELD_ID),
                           buff=True)
            else:
                self.start_trap(sender)
        self.save_state()

    def shields_ready(self) -> int:
        """Trap Shields received minus those used. A shield only blocks a trap that arrives after it, on arrival
        (owner, 2026-11-10: "the only time a trap can be blocked is upon receiving it")."""
        return sum(item.item == TRAP_SHIELD_ID for item in self.items_received) - self.shields_used

    def trap_choices(self) -> list:
        """What a trap could hit now: an item memory sees on your board or in your stash right now (owner, 2026-11-30:
        "it has to be proven the item is still on the board" - the log alone kept a used-up Tiny World Ticket) that
        isn't a locked card (that one must be sold anyway, owner 2026-10-01), already a trap's target, or a transform
        still being judged. Empty out of a run or without a read: the trap misses."""
        if not self.run.get("active") or self.board_read is None:
            return []
        targeted = {t["instance"] for t in self.run.get("traps", [])} | set(self.run.get("held", {})) \
            | set(self.pending_transforms)
        return [i for i in self.board_read if i not in targeted]

    def start_trap(self, sender: str = "") -> None:
        """Pick a random item the player holds; it must be sold by the end of the day before its deadline (trap_due).
        sender: " from X"."""
        choices = self.trap_choices()
        if not choices:  # not in a run, or holding nothing it can target: the trap misses
            self.event("Sell Trap DODGED - you had nothing it could make you sell.")
            self.toast(f"Sell Trap{sender} DODGED!", cards=self.item_pictures(SELL_TRAP_ID))
            return
        instance = random.choice(choices)
        guid = self.board_read[instance]
        # after the day's PvP fight the day is over: it counts as hour 1 of the next (owner, 2026-11-10)
        day = self.run.get("day", 1) + (self.run.get("pvp_day") == self.run.get("day", 1))
        deadline = day + self.setting("sell_trap_days")
        self.run.setdefault("traps", []).append({"instance": instance, "guid": guid, "deadline": deadline})
        name = self.card_name(guid)
        self.event(f"SELL TRAP! Sell {name} {trap_due(deadline)}, or this run is lost at that day's PvP fight.",
                   warning=True)
        self.beep()
        self.toast(f"SELL TRAP{sender}! Sell {name} {trap_due(deadline)}.", trap=True,
                   cards=self.item_pictures(SELL_TRAP_ID))
        self.update_block_banner()
        self.refresh_padlocks()  # the burning skull on the card (trapped)

    def trap_target(self, trap: dict) -> str:
        """What a Sell Trap wants sold: the card, or what it turned into (the log doesn't name that)."""
        name = self.card_name(trap["guid"])
        return f"what {name} turned into" if trap.get("transformed") else name

    def card_name(self, guid: str) -> str:
        return CARDS_BY_GUID[guid].name if guid in CARDS_BY_GUID else "that new item"

    def overdue_traps(self) -> list:
        return [t for t in self.run.get("traps", []) if self.run.get("day", 1) >= t["deadline"]]

    def notice(self, key: str, text: str) -> None:
        """A patch-related warning, shown once per session in the client and above the game."""
        if key in self.notices_shown:
            return
        self.notices_shown.add(key)
        self.event(text, warning=True)
        self.toast(text)

    def handle_version(self, event: GameVersion) -> None:
        if GAME_VERSION != "unknown" and event.version != GAME_VERSION:
            self.notice("version", f"The Bazaar was updated (this apworld was made for {GAME_VERSION}, you have "
                                   f"{event.version}). Everything keeps working; anything the patch added just "
                                   f"isn't part of this seed. A newer apworld will include it.")

    def handle_unrecognized_run(self) -> None:
        self.notice("format", "The client can't recognise run starts in The Bazaar's log anymore (probably a patch). "
                              "Checks can't be detected until the apworld is updated.")

    def blocked_reason(self) -> Optional[str]:
        """Why checks can't be sent right now, or None. Every check a run can earn goes through this."""
        if not self.run.get("active"):
            return None
        if self.run.get("deathlink_owed"):
            return "- DEATHLINK: CONCEDE THIS RUN"
        if self.run.get("concede_reason"):
            return self.run["concede_reason"]
        if self.run.get("forfeit"):
            way = "CONCEDE THIS RUN" if self.run["forfeit"].get("trap") else "USE A LOCK BYPASS OR CONCEDE"
            return f"- YOU KEPT {' AND '.join(self.run['forfeit']['names']).upper()} INTO A PVP FIGHT: {way}"
        if not self.run.get("counting"):
            return f"- {self.run.get('hero', 'this hero').upper()} IS LOCKED: CONCEDE THIS RUN"
        events = sorted({self.event_name(g).upper() for g in self.run.get("event_blocks", [])})
        if events:
            return f"- YOU WENT INTO {' AND '.join(events)}, WHICH {'IS' if len(events) == 1 else 'ARE'} LOCKED"
        names = sorted({CARDS_BY_GUID[g].name.upper() for g in self.run.get("held", {}).values()}
                       | {self.trap_target(t).upper() for t in self.overdue_traps()})
        if names:
            return f"UNTIL {' AND '.join(names)} {'IS' if len(names) == 1 else 'ARE'} SOLD"
        return None

    def clear_blocks(self) -> None:
        """/unblock confirm: an escape hatch if tracking breaks. Logged so it's never silent."""
        logger.warning(f"Blocks cleared by hand (/unblock): {self.blocked_reason()}")
        allowed = self.run.get("hero") in self.setting("heroes")  # a hero outside the seed never counts
        self.run.update(held={}, traps=[], deathlink_owed=False, counting=allowed, legal=allowed, concede_reason=None,
                        event_blocks=[])
        # a run kept into a PvP fight too (owner 2026-11-26: a Sell Trap on a used-up Tiny World Ticket locked the run
        # and /unblock left it locked); the checks it held back go out, as after a Lock Bypass
        self.run.pop("forfeit", None)
        self.save_state()
        self.update_block_banner()
        self.send_withheld()
        self.refresh_padlocks()  # the burning skull and held-card padlocks go with their blocks

    def update_deathlink_notice(self) -> None:
        """The DEATHLINK notice: up for as long as the run that got it lasts, gone once it ends (owner, 2026-10-02:
        no Done button, "only goes away on concede"). Also back after a client restart mid-run."""
        if self.overlay:
            owed = self.run.get("active") and self.run.get("deathlink_owed") and not self.on_menu
            text = self.run.get("deathlink_cause", "Someone died.") if owed else None
            if text != self.deathlink_shown:
                self.deathlink_shown = text
                self.overlay.show_deathlink(text)

    def update_block_banner(self) -> None:
        self.update_deathlink_notice()
        if self.overlay and self.run.get("active") and self.on_menu:  # see handle_on_menu
            self.overlay.show_locked(None, [])
        elif self.overlay:
            reason = self.blocked_reason()
            held = self.run.get("held", {}) if self.run.get("active") else {}
            bypass = self.bypasses_ready() > 0  # each held card gets a "Use Bypass" button
            kept = self.run.get("forfeit") if self.run.get("active") else None
            lines = []
            if kept:  # one bypass covers the run and its cards (use_bypass), so they get no buttons of their own
                text = f"Kept {', '.join(kept['names'])} into a PvP fight"
                lines.append((f"{text} - USE BYPASS OR CONCEDE", FORFEIT) if bypass and not kept.get("trap")
                             else f"{text} - CONCEDE THIS RUN")
            lines += [(f"{self.held_text(g)} - SELL OR USE BYPASS", g) if bypass and not (kept and g in kept["cards"])
                      else self.held_text(g) for g in held.values()]
            # hours 4-5 holding a blocker: the same notice, louder (owner, 2026-11-09: "bolder and surrounded by flames")
            danger = bool(self.run.get("active") and not kept and self.before_pvp() and self.pvp_blockers())
            if danger:
                lines.insert(0, "SELL IT BEFORE THE PVP FIGHT OR THIS RUN IS LOST")
                if self.run.get("warned_day") != self.run.get("day"):
                    self.run["warned_day"] = self.run.get("day")
                    self.beep()
            for g in self.run.get("event_blocks", []) if self.run.get("active") else []:
                text = f"{self.event_name(g)} (locked event)"
                lines.append((f"{text} - USE BYPASS OR CONCEDE", g) if bypass else f"{text} - CONCEDE THIS RUN")
            upcoming = [t for t in self.run.get("traps", []) if t not in self.overdue_traps()] \
                if self.run.get("active") else []
            lines += [f"Sell Trap: sell {self.trap_target(t)} {trap_due(t['deadline'])}"
                      for t in upcoming]
            title = f"CHECKS ARE BLOCKED {reason}" if reason else ("SELL TRAP" if upcoming else None)
            trap = bool(self.run.get("traps")) and bool(self.run.get("active"))
            self.overlay.show_locked(title, lines, blocked=bool(reason), trap=trap, danger=danger)

    async def send_run_checks(self, names) -> None:
        """The only way checks earned in a run are sent: refused while cheating (locked hero or locked card)."""
        reason = self.blocked_reason()
        if reason and self.run.get("forfeit"):  # kept for a Lock Bypass to send (owner, 2026-11-09)
            withheld = self.run.setdefault("withheld", [])
            withheld += [n for n in names if n not in withheld]
            self.save_state()
        if reason:
            self.event(f"CHECKS ARE BLOCKED {reason}. Not sent: {', '.join(names)}", warning=True)
            self.beep()
            self.toast(f"CHECK NOT SENT: {', '.join(names)}", warning=True)
            return
        await self.send_checks(names)

    def handle_gain(self, event: CardGained) -> None:
        if self.run.get("active"):
            self.run.setdefault("inventory", {})[event.instance] = event.guid
            self.unexplained.pop(event.instance, None)
            made = self.run.setdefault("transformed", [])
            if event.instance in made:  # memory took it for a spawn before its log line came: the log wins
                made.remove(event.instance)
            if event.instance in self.run.get("held", {}):
                return  # already judged (as a spawn), already said
            if self.event_frees(self.current_event):
                made.append(event.instance)  # The Cult hands these out: free (owner, 2026-10-07)
                self.save_state()
                return
        # A card that isn't in the data (Pelt, Midsworth's Package: items only one event or monster hands out) is
        # simply never locked - nothing to tell the player (owner, 2026-10-02). A patch is the version notice's job.
        if not self.run.get("active"):
            return
        shop = self.encounter.guid if self.encounter and self.encounter.guid in self.run_locked_events() else None
        if shop and event.guid in CARDS_BY_GUID and event.guid not in self.run.get("bypassed", []):
            self.run.setdefault("held_at", {})[event.instance] = shop  # anything taken at a locked merchant
        elif event.guid not in self.run_locked_guids():
            return
        self.run.setdefault("held", {})[event.instance] = event.guid
        how = "bought" if event.bought else "got"
        self.event(f"You {how} {self.held_text(event.guid)}, which is still locked! "
                   "CHECKS ARE BLOCKED until you sell it.", warning=True)
        self.beep()
        self.refresh_held()

    def handle_transform(self, event: CardTransformed) -> None:
        """A card turned into another. The old one stops counting - a held locked card no longer blocks checks - and
        what it became follows the Created Items option (owner, 2026-10-07): allowed, allowed in the special cases,
        or judged like any card you take once memory says what it is. A fight's own transforms never count: "it
        only pertains to the fight and afterward will be reset to before the fight". But some cards transform when a
        fight ends (Assembly Line, Fairy Statue), and the log writes those before it leaves the replay too - so a
        transform logged in a fight waits until it's over: memory shows whether it stayed (judge_created)."""
        if not self.run.get("active"):
            return
        if event.in_fight:
            if not self.quiet:  # (a replay can't look: ignored, as a fight transform)
                self.fight_transforms[event.new] = (event.old, time.monotonic())
            return
        self.apply_transform(event.old, event.new)

    def apply_transform(self, old_instance: str, new: str) -> None:
        old = self.run.get("inventory", {}).pop(old_instance, None)
        was_made = old_instance in self.run.get("transformed", [])
        for trap in self.run.get("traps", []):  # a Sell Trap follows its card (the old one can't be sold any more)
            if trap["instance"] == old_instance:
                trap.update(instance=new, transformed=True)
                self.update_block_banner()
        self.run.get("held_at", {}).pop(old_instance, None)
        free = self.quiet or self.transform_free(old, was_made)  # replaying the log: memory can't say what it became
        if free:
            self.allow_made(new)
        else:
            self.pending_transforms[new] = time.monotonic()
        guid = self.run.get("held", {}).pop(old_instance, None)
        if guid:
            then = "that's allowed." if free else "checking what it became."
            self.event(f"{CARDS_BY_GUID[guid].name} transformed into another card - {then}"
                       + ("" if self.run.get("held") else " Checks unblocked."))
            self.refresh_held()
        else:
            self.save_state()
        self.refresh_padlocks()

    def event_frees(self, event: Optional[str]) -> bool:
        """Cards made in this event are free: The Cult always, Wink unless the seed says Locked."""
        return event == CULT or (event in FREE_EVENTS and self.setting("created_items") != CreatedItems.option_locked)

    def transform_free(self, old: Optional[str], was_made: bool) -> bool:
        """Special Cases: the first transform of one of Mak's Reagents, and anything Wink or The Cult does."""
        level = self.setting("created_items")
        if level == CreatedItems.option_allowed or self.event_frees(self.current_event):
            return True
        reagent = old in CARDS_BY_GUID and "Reagent" in CARDS_BY_GUID[old].tags and not was_made
        return level == CreatedItems.option_special_cases and reagent

    def fixed_spawn(self, guid: str, now: float) -> bool:
        """A card one of your items always spawns (Temporary Shelter -> Scrap): the item is still yours, or you sold it
        moments ago."""
        sources = {source for source, made in {**FIXED_SPAWNS, **OWNER_SPAWNS}.items() if guid in made}
        sold = {g for when, g in self.recent_sold if now - when < SOLD_MEMORY}
        return bool(sources & (set(self.run.get("inventory", {}).values()) | sold))

    def sold_reward(self, now: float) -> bool:
        """A card you just sold that hands out random rewards explains this card (owner 2026-11-13: Farai's packages,
        "these rewards should be a special case"; Shipment's 3 Small items): each sale explains as many cards as it
        hands out (data.SOLD_DEALS, from the game's data: Shipment's "upon being sold turns into 3 small items, that
        should be allowed in the special cases as well"), then it's used up."""
        for reward in self.sold_rewards:
            if reward[1] > 0 and now - reward[0] < SOLD_MEMORY:
                reward[1] -= 1
                return True
        return False

    def allow_made(self, instance: str) -> None:
        self.run.setdefault("transformed", []).append(instance)

    def judge_made(self, instance: str, guid: str, how: str) -> None:
        """A created card under the Locked rule (or outside the special cases): it blocks checks if it's locked."""
        if guid not in self.run_locked_guids():
            return
        self.run.setdefault("held", {})[instance] = guid
        self.event(f"A card {how} {self.held_text(guid)}, which is still locked! CHECKS ARE BLOCKED until you sell "
                   "it or transform it again.", warning=True)
        self.beep()
        self.refresh_held()

    def read_board(self, snapshot: Optional[Snapshot]) -> None:
        """Keep board_read (what memory proves you hold) for the Sell Trap, land a trap that waited for it, and clear a
        trap whose item memory hasn't seen for TRANSFORM_WAIT - used up, like a ticket (owner, 2026-11-30). A read
        counts only off fights and when the Run read worked (level read in the same go; a failed read gives an empty
        board, never proof the board is empty), and never for a saved run this game session hasn't resumed yet: while
        the game loads it, memory shows an empty board (owner's log 2026-11-30: two traps dodged 4 s before "Resumed")."""
        if snapshot is None or snapshot.state is None or snapshot.state in FIGHT_SCREENS or snapshot.level is None \
                or self.run.get("active") and self.run.get("log") != self.log_session:
            self.board_read = None
            return
        self.board_read = {i: g for _slot, g, i in snapshot.board + snapshot.stash if i and g}
        if self.trap_waiting:
            self.receive_traps()
        if not self.run.get("active") or self.quiet:
            return
        now, traps = time.monotonic(), self.run.get("traps", [])
        self.trap_missing = {i: t for i, t in self.trap_missing.items() if any(x["instance"] == i for x in traps)}
        gone = []
        for trap in traps:
            if trap["instance"] in self.board_read:
                self.trap_missing.pop(trap["instance"], None)
            elif now - self.trap_missing.setdefault(trap["instance"], now) >= TRANSFORM_WAIT:
                gone.append(trap)
        if gone:
            self.run["traps"] = [t for t in traps if t not in gone]
            for trap in gone:
                self.trap_missing.pop(trap["instance"], None)
                self.event(f"Sell Trap done - {self.trap_target(trap)} is gone.")
            self.update_block_banner()
            self.save_state()
            self.refresh_padlocks()

    def judge_created(self, snapshot: Optional[Snapshot]) -> None:
        """Created items from memory (owner, 2026-10-07; docs/CREATED-ITEMS.md). Your board and stash are compared
        with the log: a card no log line explains after SPAWN_GRACE was spawned by the game, and a transform's new
        card gets its template here. Nothing during fights; nothing in a quiet replay."""
        if not self.run.get("active") or self.quiet:
            return
        now, changed = time.monotonic(), False
        if snapshot is None:  # memory is off: a transform waiting for it can't be told, so it's allowed
            self.adopted = False
            for new, when in list(self.pending_transforms.items()):
                if now - when > TRANSFORM_WAIT:
                    del self.pending_transforms[new]
                    self.allow_made(new)
            return
        if snapshot.state in FIGHT_SCREENS:
            return
        cards = {instance: guid for _slot, guid, instance in snapshot.board + snapshot.stash if instance and guid}
        inventory = self.run.setdefault("inventory", {})
        if not self.adopted:  # already there when memory first looked: from before the client watched
            self.adopted = True
            for instance, guid in cards.items():
                if instance not in self.pending_transforms and instance not in self.fight_transforms:
                    inventory.setdefault(instance, guid)
        for new, (old, when) in list(self.fight_transforms.items()):  # the fight is over: did they stay?
            if new in cards:  # kept (a transform when the fight ended): the usual rules
                del self.fight_transforms[new]
                self.apply_transform(old, new)
                changed = True
            elif (old in cards and now - when > UNDONE_AFTER) or now - when > TRANSFORM_WAIT:
                del self.fight_transforms[new]  # undone with the fight (or never seen): nothing happened
        for new, when in list(self.pending_transforms.items()):
            if new in cards:
                del self.pending_transforms[new]
                inventory[new] = cards[new]
                self.judge_made(new, cards[new], "transformed into")
                changed = True
            elif now - when > TRANSFORM_WAIT:  # gone before memory saw it (sold, transformed again)
                del self.pending_transforms[new]
                self.allow_made(new)
        made = set(self.run.get("transformed", []))
        level = self.setting("created_items")
        for instance, guid in cards.items():
            if instance in inventory or instance in made or instance in self.pending_transforms \
                    or instance in self.fight_transforms:
                continue
            first, event = self.unexplained.setdefault(instance, (now, self.current_event))
            if now - first < SPAWN_GRACE:
                continue
            del self.unexplained[instance]
            inventory[instance] = guid
            changed = True
            if level == CreatedItems.option_allowed or self.event_frees(event) \
                    or (level == CreatedItems.option_special_cases
                        and (self.fixed_spawn(guid, now) or self.sold_reward(now))):
                self.allow_made(instance)
            else:
                self.judge_made(instance, guid, "appeared:")
        for instance in list(self.unexplained):
            if instance not in cards:  # sold or gone within the grace period
                del self.unexplained[instance]
        if changed:
            self.save_state()
            self.refresh_padlocks()

    def handle_sold(self, event: CardSold) -> None:
        sold = self.run.get("inventory", {}).pop(event.instance, None)
        if sold:
            now = time.monotonic()
            self.recent_sold = [s for s in self.recent_sold if now - s[0] < SOLD_MEMORY] + [(now, sold)]
            count = SOLD_DEALS.get(sold, 0)
            self.sold_rewards = [r for r in self.sold_rewards if r[1] > 0 and now - r[0] < SOLD_MEMORY] \
                + ([[now, count]] if count else [])
        traps = self.run.get("traps", [])
        if any(t["instance"] == event.instance for t in traps):
            self.run["traps"] = [t for t in traps if t["instance"] != event.instance]
            self.event("Sell Trap done.")  # no pop-up: the notice going away says it (owner, 2026-11-12)
            self.update_block_banner()
            self.save_state()
        self.run.get("held_at", {}).pop(event.instance, None)
        guid = self.run.get("held", {}).pop(event.instance, None)
        if guid:
            self.event(f"Sold {CARDS_BY_GUID[guid].name}." + ("" if self.run.get("held") else " Checks unblocked."))
            self.refresh_held()

    def blockers(self) -> List[str]:
        """What you hold that blocks checks: locked cards (from a locked merchant too) and overdue Sell Trap items."""
        return sorted({CARDS_BY_GUID[g].name for g in self.run.get("held", {}).values()}
                      | {self.trap_target(t) for t in self.overdue_traps()})

    def pvp_blockers(self) -> List[str]:
        """What locks the run if you take it into today's PvP fight: the blockers, plus every Sell Trap item whose
        deadline is tomorrow - this fight is its last before the deadline (owner, 2026-11-10: "This also applies to
        sell traps"). A monster fight still only counts blockers(): the trap isn't due yet."""
        day = self.run.get("day", 1)
        return sorted(set(self.blockers())
                      | {self.trap_target(t) for t in self.run.get("traps", []) if day >= t["deadline"] - 1})

    def before_pvp(self) -> bool:
        """After the day's monster fight and before its PvP fight (hours 4-5): nothing in between sends a check, so
        it's the last chance to sell (owner, 2026-11-09)."""
        return self.run.get("monster_day") == self.run.get("day")

    def handle_fight(self, event: FightStarted) -> None:
        if event.pvp:
            self.run.pop("monster_day", None)  # the flaming warning's window ends
            self.run["pvp_day"] = self.run.get("day", 1)  # a Sell Trap from now on starts tomorrow (start_trap)
        active = self.run.get("active")
        kept = self.pvp_blockers() if active and event.pvp and not self.run.get("forfeit") else []
        blockers = kept or (self.blockers() if active else [])
        if not blockers:
            return
        names = ", ".join(blockers)
        self.beep()
        if kept:
            # Owner, 2026-11-09: a locked item kept past a day (into its PvP fight) helped the run - "I would constitute
            # that as cheating and the run should be invalid". Only a Lock Bypass brings the run back (it then sends
            # the checks refused meanwhile); otherwise concede.
            # a Sell Trap's item among them: no Lock Bypass brings it back, concede (owner, 2026-11-10: "it cant be
            # used with a sell trap period")
            trapped = {self.trap_target(t) for t in self.run.get("traps", [])} & set(blockers)
            self.run["forfeit"] = {"cards": sorted(set(self.run.get("held", {}).values())), "names": blockers,
                                   "trap": bool(trapped)}
            way = "Concede it." if trapped else "Use a Lock Bypass or concede."
            self.event(f"You went into a PvP fight holding {names}: this run no longer counts. {way}", warning=True)
            self.save_state()
            self.update_block_banner()
            return
        self.event(f"You went into a fight holding locked cards ({names}). Nothing from this fight counts.",
                   warning=True)

    def handle_snapshot(self, snapshot: Optional[Snapshot]) -> None:
        """A new reading from memory (None: the reader is off). The padlocks are redone when what's on screen
        changed; the shop warning when what's on offer at the current merchant did (you bought a card, rerolled, or
        memory caught up with the log)."""
        before, self.memory = self.memory, snapshot
        if menu_hidden(before) != menu_hidden(snapshot) and self.overlay:
            self.overlay.show_menu(self.menu_data())  # the reader came on or off, or a run's end screen came or went
        # every reading, not only when the offers change: memory can have them a reading before the screen reads as
        # the choice, and a friend's v0.9.0 game got three padlocked events with none let through (2026-10-06)
        self.check_choice_screen(snapshot)
        seen = lambda s: (s.state, items_on_screen(s), event_screen(s), s.level, s.stash, s.board) if s else None
        now = time.monotonic()
        blip = snapshot is not None and snapshot.state is None  # a read caught mid-change, or a screen between screens
        self.no_screen_since = (self.no_screen_since or now) if blip else 0.0
        if seen(before) != seen(snapshot) or self.padlocks_held:
            self.refresh_padlocks()
        if self.encounter and offers_at(before, self.encounter.guid) != offers_at(snapshot, self.encounter.guid):
            self.handle_encounter(self.encounter)
        self.check_run_lost(snapshot)
        self.judge_created(snapshot)
        self.read_board(snapshot)
        if snapshot and self.slot_data and self.run.get("active") and self.run.get("resync") \
                and snapshot.day and snapshot.victories is not None:
            self.run.pop("resync")
            Utils.async_start(self.resync_run(snapshot.day, snapshot.victories))

    async def resync_run(self, day: int, victories: int) -> None:
        """A run resumed after a game restart: the game may have moved on while it was closed (2026-10-06: closed
        during the day-1 PvP fight, it came back on day 2 with the win counted, and the log never said so). Memory's
        Run.Day and Run.Victories say where it really is: the missed PvP win and days are sent, and the new log's
        days are counted from the real day."""
        hero, last = self.run["hero"], self.run["day"]
        if day <= last:
            return
        self.run["day_offset"] = day - 1  # the new log counts its days from 1 again, from the day the game is on
        missed = victories - self.run.get("wins", 0)
        if missed > 0:
            self.run["wins"] = victories
            # a game closed mid-fight finishes that fight: one more win and the next day means the last day's fight
            if missed == 1 and day == last + 1 and self.setting("pvp_win_checks") and last <= self.setting("max_day"):
                await self.send_run_checks([pvp_location(hero, last)])
        self.event(f"The game moved on to day {day} while it was closed: catching up.")
        for missed_day in range(last + 1, day + 1):
            await self.handle_day(DayReached(missed_day))
        self.save_state()

    def check_run_lost(self, snapshot: Optional[Snapshot]) -> None:
        """DeathLink the moment the run-ending PvP fight is lost, not when Continue is pressed (owner 2026-09-30: the
        log only says so after Continue, "which is abusable to not do the deathlink"). Losses up with Prestige at 0,
        read during the fight itself so a concede outside a fight never counts. If memory misses it, the log's run end
        still sends it (docs/MEMORY-READER.md, "A lost run is known when the loss is counted")."""
        if not (snapshot and self.slot_data and self.run.get("active")) or self.run.get("lost_sent"):
            return
        if snapshot.losses is None or snapshot.prestige is None:
            return
        # compared with Losses before the fight, not the reading just before: a reading with no screen, or Losses
        # read a moment before prestige, between them can't hide the loss (review 2026-10-06)
        before_fight = self.run.get("losses_before_fight")
        if snapshot.state != "PVPCombat":
            self.run["losses_before_fight"] = snapshot.losses
        elif snapshot.prestige <= 0 and before_fight is not None and snapshot.losses > before_fight:
            self.run["lost_sent"] = True
            self.save_state()
            Utils.async_start(self.maybe_send_death(self.run.get("day", 0), self.run.get("wins", 0)))

    def refresh_padlocks(self) -> None:
        """Which cards get a padlock: the locked ones offered on screen (shops, level-ups, loot, events), in your
        stash, on your own board, and on a monster's board (right-clicked, or fighting you). Only which cards - where they are on
        screen, and whether they can be seen (the stash flips over the shop), is the overlay's, from memory
        (padlocks.py; owner 2026-10-15: a padlock is art on its card). New cards wait until they've turned face-up."""
        if not self.overlay:
            return
        # memory's last shop read said "no screen" a moment ago: keep what's shown (NO_SCREEN_HOLD) - from every caller,
        # not only a new reading (a stash flip or a log line during a torn read cleared them too, review 2026-11-12)
        self.padlocks_held = bool(self.no_screen_since) and time.monotonic() - self.no_screen_since < NO_SCREEN_HOLD
        if self.padlocks_held:
            return
        self.refresh_guide()  # the same moments change what the Item Guide shows
        active, snapshot = self.run.get("active"), self.memory
        still = active and snapshot and snapshot.state in BOARD_PADLOCK_STATES
        templates = {instance: template for _slot, template, instance in
                     (list(snapshot.board) + list(snapshot.stash) if still else [])}
        yours = self.to_sell(snapshot.board) + self.to_sell(snapshot.stash) if still else []
        monster = self.board_ui.monster_items if active and self.board_ui else ()  # see BoardUI.monster_items
        templates.update(monster)
        yours += [key for key, template in monster if template in self.run_locked_guids()]
        # the card a Sell Trap wants sold: the burning skull instead of a padlock (owner 2026-11-16)
        trapped = self.trapped(snapshot.board) + self.trapped(snapshot.stash) if still else []
        self.overlay.show_board_padlocks([Padlock(card=card, why=self.locked_behind(templates.get(card)))
                                          for card in yours]
                                         + [Padlock(card=card, kind="sell_trap") for card in trapped])
        events = event_screen(snapshot) if active else None
        marking = active and snapshot and snapshot.state in EVENT_SCREENS and \
            any(o.kind in (MONSTER_CARD_KIND, PVP_CARD_KIND) for o in snapshot.offers)
        if events or marking:  # a choice: a padlock on each locked event (docs/ENCOUNTER-LOCKS.md), an AP marker on
            # each monster/PvP card with a check still to get (check_markers)
            key, offers = events or (f"{EVENT_SCREENS[snapshot.state]}-{len(snapshot.offers)}", snapshot.offers)
            new = self.padlock_rows.get(key) != tuple(o.instance for o in offers)
            self.padlock_rows[key] = tuple(o.instance for o in offers)
            locked = self.run_locked_events()
            marks = self.check_markers(offers, snapshot.day or self.run.get("day", 1),
                                       snapshot.victories if snapshot.victories is not None else self.run.get("wins", 0))
            shut = [(i, o) for i, o in enumerate(offers) if o.kind in EVENT_KINDS and o.template in locked]
            buttons = [Padlock(card=o.instance, place=i, kind="bypass", bypass=o.template) for i, o in shut] \
                if self.bypasses_ready() > 0 else []
            self.overlay.show_padlocks([Padlock(card=o.instance, place=i, why=self.event_locked_behind(o.template))
                                        for i, o in shut] + buttons + marks, reveal=new)
            return
        items = items_on_screen(snapshot) if active else None
        if not items:
            self.overlay.show_padlocks([])
            return
        ids = tuple(o.instance for o in items)
        new = not set(ids) <= set(self.padlock_rows.get(snapshot.state, ()))  # a bought card isn't a new row
        if new:
            self.padlock_rows[snapshot.state] = ids
        locked = self.run_locked_guids()
        self.overlay.show_padlocks([Padlock(card=o.instance, place=i, why=self.locked_behind(o.template))
                                    for i, o in enumerate(items) if o.template in locked], reveal=new)

    def to_sell(self, cards) -> List[str]:
        """The instance ids among yours (memreader's stash or board: (slot, template, id)) that block checks until
        sold: exactly the held copies (run["held"]), so with two copies of a card the padlock says which one to sell
        (owner 2026-11-16: "I wouldn't know which one I would need to sell so a padlock on it would be nice"). A copy
        bought at a locked merchant is held though the card isn't locked; a copy allowed as created, bypassed, or
        already yours when the client started watching isn't. Was: every copy of a locked card (2026-10-14)."""
        held = self.run.get("held", {})
        return [instance for _slot, _template, instance in cards if instance in held]

    def trapped(self, cards) -> List[str]:
        """The instance ids among yours that a Sell Trap wants sold (run["traps"]; the trap never picks a held card,
        trap_choices)."""
        targets = {t["instance"] for t in self.run.get("traps", [])}
        return [instance for _slot, _template, instance in cards if instance in targets]

    def refresh_guide(self) -> None:
        """The Item Guide (owner, 2026-10-01): your hero and the cards you may not hold, and what's on offer on
        screen right now - read from memory, so level-ups and events' items too - or, when memory can't say, the
        merchant the log says you're at."""
        if not (self.overlay and self.shop_guide):
            return
        active = self.run.get("active")
        self.overlay.guide_context(self.run.get("hero") if active else self.menu_hero,
                                   self.run_locked_guids() if active else self.locked_guids())
        snapshot = self.memory
        items = items_on_screen(snapshot) if active and not (self.board_ui and self.board_ui.inventory) else None
        guid = snapshot.encounter if items else (self.encounter.guid if self.encounter and active else None)
        if not items and not guid:
            self.overlay.show_board(None, [], None)
            return
        title = EVENT_NAMES.get(guid) or SCREEN_TITLES.get(snapshot.state if snapshot else None, "On offer")
        encounter = ENCOUNTER_OF.get(guid)
        merchant = encounter.ap_id if encounter and encounter.merchant else None  # the Item Guide's MERCHANTS key
        self.overlay.show_board(title, [o.template for o in items or ()], merchant)

    def handle_on_menu(self, on_menu: bool) -> None:
        """The game is on its main menu (a run may be open behind "Resume"). Nothing about the current run shows
        there (owner, 2026-10-14: "you cant even concede a run on that screen so it is not worthwhile to have anything
        pertaining to a current run on the main menu"); it all comes back on Resume."""
        if on_menu != self.on_menu:
            self.on_menu = on_menu
            self.update_block_banner()
            self.update_status()

    def handle_board_open(self, board: Optional[bool]) -> None:
        """A run's board is up (True), the main menu (False), or unreadable (None). The board opens before the log
        says the run started - the menu's hero panel flashed in between (owner's recording, 2026-10-15) - so it
        hides on this too."""
        if board != self.board_open:
            self.board_open = board
            self.update_status()
        self.handle_on_menu(board is False)

    def handle_menu_layers(self, layers: Optional[int]) -> None:
        if layers != self.menu_layers:
            self.menu_layers = layers
            if self.overlay:
                self.overlay.show_menu_covered(bool(layers))  # straight to the overlay's fast tick, not its queue
            self.update_status()

    def handle_hero_prefs(self, prefs) -> None:
        """Your Random setting changed (memory): the menu panel's warning follows it."""
        if prefs != self.hero_prefs:
            self.hero_prefs = prefs
            self.update_status()

    def handle_board_ui(self, ui) -> None:
        """The board's on-screen flags (memreader.BoardUI, or None): the padlocks hide or fade by them, and swap to
        the stash's own while it's open, or a right-clicked monster's items' while its board shows."""
        if ui != self.board_ui:
            opened = bool(ui and ui.inventory) != bool(self.board_ui and self.board_ui.inventory) \
                or (ui.monster_items if ui else ()) != (self.board_ui.monster_items if self.board_ui else ())
            self.board_ui = ui
            if self.overlay:
                self.overlay.show_board_ui(ui)
                if opened:
                    self.refresh_padlocks()

    def judge_event(self, event: EncounterEntered) -> None:
        """You picked a merchant or event. A locked merchant (or an event that hands out items) is fine to visit,
        but what you take there counts as locked (handle_gain); any other locked event blocks checks for the rest
        of the run, until a Lock Bypass is used on it (owner, 2026-10-01)."""
        if not self.run.get("active") or event.guid not in self.run_locked_events():
            return
        name = self.event_name(event.guid)
        # a lockable level-up (items.LEVEL_UPS) is judged like Shiny! whatever its version hands out (review
        # 2026-12-23: Surprise Me's skill-only versions aren't item offers and blocked the whole run)
        if event.guid in MERCHANT_DATA or event.guid in OFFER_DATA or event.guid in LEVEL_UP_NAMES:
            self.event(f"{name} is locked: anything you take here blocks checks until you sell it.", warning=True)
            self.toast(f"{name.upper()} IS LOCKED: anything you take here blocks checks", warning=True)
            return
        if event.guid not in self.run.setdefault("event_blocks", []):
            self.run["event_blocks"].append(event.guid)
        bypass = self.bypasses_ready() > 0
        self.event(f"You went into {name}, which is locked! CHECKS ARE BLOCKED for the rest of this run"
                   + (" unless you use a Lock Bypass." if bypass else "."), warning=True)
        self.beep()
        self.toast(f"{'USE BYPASS OR CONCEDE' if bypass else 'CONCEDE THIS RUN'}: {name} is locked",
                   warning=True)
        self.update_block_banner()
        self.save_state()

    def check_choice_screen(self, snapshot: Optional[Snapshot]) -> None:
        """A choice screen where every option is a locked event lets the least rare one through (owner, 2026-10-01),
        with a message saying so. Safe to call on every reading: once one is let through the screen isn't all
        locked any more."""
        if not (snapshot and self.run.get("active") and snapshot.state in EVENT_SCREENS):
            return
        guid = let_through(snapshot.offers, self.run_locked_events())
        if guid:
            self.run.setdefault("let_through", []).append(guid)
            self.event(f"Every event here is locked, so {self.event_name(guid)} is let through.")
            self.toast(f"ALL EVENTS LOCKED: {self.event_name(guid)} is let through")
            self.save_state()

    def handle_encounter(self, event: EncounterEntered) -> None:
        merchant = MERCHANT_DATA.get(event.guid) or OFFER_DATA.get(event.guid)
        if not merchant or not self.run.get("active"):
            return
        self.encounter = event
        verb = "sell" if event.guid in MERCHANT_DATA else "offer"
        locked = self.run_locked_guids()
        stock = possible_stock(merchant["stock"], self.run["hero"], (CARDS_BY_GUID[g] for g in locked))
        offers = offers_at(self.memory, event.guid)
        if offers is not None:  # exactly what's on screen: only those are named (and padlocked, refresh_padlocks)
            names = [self.card_name(o.template) for o in offers if o.template in locked]
        else:
            names = sorted(c.name for c in stock)
        if names:
            how = "offers" if offers is not None else f"may {verb}"
            logger.info(f"{merchant['name']} {how} these locked cards: {', '.join(names)}", extra=FILE_ONLY)
        self.refresh_guide()

    def handle_encounter_left(self) -> None:
        self.encounter = None
        self.refresh_guide()

    async def handle_monster(self, event: MonsterFought) -> None:
        if self.run.get("active"):  # from here to the PvP fight: the flaming warning (see before_pvp)
            self.run["monster_day"] = event.day
            self.update_block_banner()
        if not self.run.get("active") or not event.won:
            return
        monster = MONSTERS.get(event.guid)
        if not monster:
            # added by a patch: its rarity is unknown, so it counts as the lowest rarity that day
            self.notice("monster", "You beat a monster this apworld doesn't know (added by a patch). "
                                   "It counts as a Bronze monster until the apworld is updated.")
            monster = {"name": "a new monster", "tier": "Bronze"}
        self.event(f"Beat {monster['name']} ({monster['tier']}) on day {event.day}.")
        beaten = self.monster_checks(event.day, monster["tier"])
        if beaten:
            await self.send_run_checks(beaten)

    def monster_checks(self, day: int, tier: str) -> List[str]:
        """The checks beating a monster of this rarity on this day sends: that day's monster checks of its rarity and
        every lower one. The one rule for sending them and for the AP marker on a monster's card (check_markers)."""
        return [monster_location(self.run["hero"], day, t) for t in self.tiers(day)
                if TIERS.index(t) <= TIERS.index(tier)]

    def pvp_checks(self, day: int, wins: int) -> List[str]:
        """The checks winning this day's PvP fight could send (handle_pvp, handle_run_end): its PvP-win check, and the
        10-wins check when it would be the 10th win."""
        hero = self.run["hero"]
        checks = [pvp_location(hero, day)] if self.setting("pvp_win_checks") and day <= self.setting("max_day") else []
        return checks + ([win_location(hero)] if wins + 1 >= WINS_TO_WIN else [])

    def check_markers(self, offers, day: int, wins: int) -> List[Padlock]:
        """An AP marker on each monster or PvP card whose fight would complete a check you haven't got yet: green if
        one of them is in logic, yellow if not - never one for checks already done (owner 2026-11-13: "green = in
        logic, yellow = out of logic. NO GREY")."""
        states = {check.name: (done, in_logic) for check, done, in_logic in self.check_states(self.run["hero"])}
        marks = []
        for i, offer in enumerate(offers):
            if offer.kind == MONSTER_CARD_KIND:
                names = self.monster_checks(day, (MONSTERS.get(offer.template) or {}).get("tier", "Bronze"))
            elif offer.kind == PVP_CARD_KIND:
                names = self.pvp_checks(day, wins)
            else:
                continue
            open_checks = [states[n] for n in names if n in states and not states[n][0]]
            if open_checks:
                marks.append(Padlock(card=offer.instance, place=i,
                                     marker="green" if any(logic for _done, logic in open_checks) else "yellow"))
        return marks

    async def handle_pvp(self, event: PvPFought) -> None:
        if not self.run.get("active"):
            return
        if event.won:  # what a lost run's DeathLink says depends on how far it got (see deathlink_lines)
            self.run["wins"] = self.run.get("wins", 0) + 1
            self.save_state()
        # Mid-run the log doesn't say who won, but "Waiting for N exit tasks" only follows a won fight: it matched
        # all 10 answers in the user's Karnok run (2026-09-28), so wins are counted from it (user: "yes on the pvp
        # win auto count"). The 10-wins check itself comes with the run's end (handle_run_end).
        checks = [c for c in self.pvp_checks(event.day, 0)]
        if event.won and checks:
            await self.send_run_checks(checks)

    async def handle_run_end(self, event: RunEnded) -> None:
        if not self.run.get("active"):
            return
        hero = self.run["hero"]
        deathlink_owed = self.run.get("deathlink_owed")
        if event.victory:
            self.event(f"10 wins with {hero}!")
            # every check that hero has, even monsters skipped or lost on days the run did play (owner, 2026-10-05)
            await self.send_run_checks([c.name for c in hero_checks(hero, self.setting("max_day"), self.setting("pvp_win_checks"),
                                                                    self.tiers)])
        self.run = {**self.run, "active": False, "held": {}}
        self.refresh_held()
        self.handle_encounter_left()
        self.update_status()
        if event.victory:
            pass  # a won run never sends a DeathLink
        elif deathlink_owed:
            self.event("Run over. DeathLink paid off.")
        elif self.run.get("lost_sent"):
            pass  # memory sent it when the fight was lost; leaving from the loss screen sends nothing more
        elif event.conceded:
            if self.setting("death_link_on_concede"):
                await self.maybe_send_death(event.day, self.run.get("wins", 0), conceded=True)
            else:
                self.event("Run conceded. Conceding doesn't send a DeathLink.")
        else:
            await self.maybe_send_death(event.day, self.run.get("wins", 0))
        self.save_state()

    async def maybe_send_death(self, day: int, wins: int, conceded: bool = False) -> None:
        """Send a DeathLink unless it's off, the run doesn't count (locked hero / DeathLink owed) or amnesty applies."""
        legal = self.run.get("legal", True) and not self.run.get("deathlink_owed")
        if "DeathLink" not in self.tags or not legal:
            return
        if self.quiet:  # hours late, it would kill your friends for nothing they can see
            what = "was conceded" if conceded else "was lost"
            self.event(f"Your {self.run.get('hero', 'hero')} run {what} on day {day} while the client wasn't "
                       f"connected: no DeathLink sent.")
            return
        self.defeats_since_death += 1
        amnesty = self.setting("death_link_amnesty")
        if self.defeats_since_death > amnesty:
            self.defeats_since_death = 0
            player = self.player_names.get(self.slot, "A Bazaar player")
            text = deathlink_message(player, self.run.get("hero"), wins, conceded)
            await self.send_death(text)
            logger.info(f"DeathLink sent: {text}")  # in the client window too: the sender sees what went out
        else:
            self.event(f"Forgiven by DeathLink amnesty ({self.defeats_since_death}/{amnesty}).")
        self.save_state()

    def on_deathlink(self, data: Dict[str, Any]) -> None:
        super().on_deathlink(data)
        beep()
        cause = data.get("cause") or f"{data.get('source', 'Someone')} died."
        in_run = self.run.get("active") and not self.run.get("lost_sent")  # a lost run is over, Continue or not
        if in_run and not self.run.get("deathlink_owed"):
            self.deathlinks_received += 1
            needed = self.setting("death_links_before_concede")
            if self.deathlinks_received < needed:
                self.save_state()
                self.event(f"DeathLink survived ({self.deathlinks_received}/{needed}): {cause} Keep playing.",
                           warning=True)
                self.toast(f"DEATHLINK SURVIVED ({self.deathlinks_received}/{needed}): {cause}",
                           warning=True)
                return
            self.deathlinks_received = 0
        if in_run:
            self.run["deathlink_owed"] = True
            self.run["deathlink_cause"] = cause
            self.save_state()
            self.update_block_banner()
            self.event("DEATHLINK! Concede your current run now. "
                       "No more checks count from this run.", warning=True)
        else:
            self.event("DeathLink received while you weren't in a run. You're safe this time.")

    # --- checks & goal ------------------------------------------------------------------------------------------

    async def send_checks(self, names) -> None:
        ids = {location_name_to_id[n] for n in names if n in location_name_to_id}
        self.locations_checked |= ids
        await self.check_locations(ids)
        if ids:
            await self.store_sent(ids)
        self.check_goal()

    async def store_sent(self, ids) -> None:
        await self.send_msgs([{"cmd": "Set", "key": self.sent_key(), "default": [], "want_reply": True,
                               "operations": [{"operation": "update", "value": sorted(ids)}]}])

    def sent_key(self) -> str:
        return f"bazaar_sent_{self.team}_{self.slot}"

    def beep(self) -> None:
        if not self.quiet:
            beep()

    def toast(self, text: str, **kwargs) -> None:
        if self.overlay and not self.quiet:
            self.overlay.toast(text, **kwargs)

    def event(self, text: str, warning: bool = False) -> None:
        """A game event. The client window keeps strictly item history (user, 2026-09-28) since the overlay shows
        these; without an overlay they still show here."""
        if self.overlay and self.overlay.available:
            logger.info(text, extra=FILE_ONLY)
        else:
            (logger.warning if warning else logger.info)(text)

    def setting(self, key: str):
        """A setting of the connected seed (only seeds of this apworld version connect), or NOT_CONNECTED_SETTINGS'."""
        return self.slot_data[key] if self.slot_data else NOT_CONNECTED_SETTINGS[key]

    def tiers(self, day: int) -> list:
        """The monster rarities with a check on this day (slot_data keys are strings after the server)."""
        return self.setting("monster_tiers").get(str(day), [])

    def done(self) -> Set[int]:
        """Every check done, also those another player's collect ticked: the Tracker and counts show them, as Hollow
        Knight's client does (owner, 2026-10-15). The goal never reads this - see sent_by_you."""
        return self.checked_locations | self.sent_by_you()

    def sent_by_you(self) -> Set[int]:
        """Checks you sent yourself, from any computer (kept in the server's data storage). Collect ticks your checks
        on the server too, which won a seed on its own (owner, 2026-10-15)."""
        return set(self.stored_data.get(self.sent_key()) or ()) | self.locations_checked

    def heroes_won(self) -> list:
        """Heroes whose 10-win check you sent: the goal counts these (/status and the overlay show the same)."""
        return [h for h in self.setting("heroes") if location_name_to_id[win_location(h)] in self.sent_by_you()]

    def check_goal(self) -> None:
        if self.goal_sent or not self.slot_data:
            return
        if len(self.heroes_won()) >= self.setting("heroes_required"):
            self.goal_sent = True
            self.finished_game = True
            Utils.async_start(self.send_msgs([{"cmd": "StatusUpdate", "status": ClientStatus.CLIENT_GOAL}]))
            logger.info("Goal complete! Congratulations, champion of the Bazaar.")

    def check_states(self, hero: str) -> list:
        """[(Check, done, in logic)] for every check of a hero, from the world's own rules (locations.hero_needs and
        meets). The menu's hero list and the tracker both read this."""
        items, rules = self.hero_rules(hero)
        received = self.received_counts()
        unlocked, done = self.hero_unlocked(hero), self.done()
        return [(check, location_name_to_id[check.name] in done, unlocked and meets(needs, items, received.__getitem__))
                for check, needs in rules]

    def hero_rules(self, hero: str) -> tuple:
        """(the hero's lock item names, [(Check, needs)]): the seed's rules for a hero (locations.hero_needs), worked
        out once per seed - they never change mid-seed, and every status update needed them for all 8 heroes (~8 ms
        a call, measured 2026-11-12). Keyed by the settings they read, so a changed seed never reads stale rules."""
        key = (hero, tuple(self.setting("lock_items")), self.setting("max_day"), bool(self.setting("pvp_win_checks")),
               repr(self.setting("logic")), self.setting("event_rarity"), self.setting("power_items"),
               repr(self.slot_data.get("monster_tiers") if self.slot_data else None))
        if key not in self.rules_cache:
            by_hero, groups = lock_items_by_hero(self.setting("lock_items"))
            items = by_hero.get(hero, [])
            self.rules_cache[key] = (items, hero_needs(hero, items, LEGENDARY_ITEMS in groups, self.setting("max_day"),
                                                       bool(self.setting("pvp_win_checks")), self.tiers,
                                                       self.setting("logic"), self.setting("event_rarity"),
                                                       self.setting("power_items")))
        return self.rules_cache[key]

    def received_counts(self) -> Counter:
        """How many of each item you've received, by name; counted again only when an item arrives."""
        key = (id(self.items_received), len(self.items_received))  # a reconnect may replace the list
        if self.received_count[0] != key:
            self.received_count = (key, Counter(item_id_to_name.get(item.item) for item in self.items_received))
        return self.received_count[1]

    def hero_progress(self, hero: str) -> tuple:
        """(checks done, checks in logic) for the menu's hero list."""
        states = self.check_states(hero)
        return sum(done for _, done, _ in states), sum(in_logic for _, _, in_logic in states)

    def tracker_data(self) -> Dict[str, dict]:
        """What the tracker shows: every hero (in the seed or not) and each check's colour. User's colour rules
        (2026-09-29): grey = done, green = in logic, yellow = out of logic, red = hero locked."""
        data: Dict[str, dict] = {}
        if not self.slot_data:
            return data
        locked = self.locked_guids()
        received = self.received_ids()
        packs: Dict[str, list] = {}  # hero -> its card packs in this seed (owner 2026-11-30: shown on the tracker)
        for item_id in self.setting("lock_items"):
            pack = PACKS_BY_ITEM.get(item_id_to_name.get(item_id, ""))
            if pack:
                packs.setdefault(pack.hero, []).append(TrackedPack(pack.name, item_id in received, pack.cards))
        for hero in HEROES:
            if hero not in self.setting("heroes"):
                data[hero] = {"in_seed": False, "unlocked": False, "checks": []}
                continue
            states = self.check_states(hero)
            unlocked = self.hero_unlocked(hero)
            # the same counts as the menu's hero panel (owner 2026-11-13: "the 0/n checks and how many cards unlocked
            # per character shown on the tracker as well")
            data[hero] = {"in_seed": True, "unlocked": unlocked, **self.hero_counts(hero, states, locked),
                          "packs": packs.get(hero, []), "checks": [
                TrackedCheck(check.kind, check.day, check.tier, check.name,
                             "done" if done else "red" if not unlocked else "green" if in_logic else "yellow")
                for check, done, in_logic in states]}
        return data

    def status_line(self) -> tuple:
        """The overlay's status line: (text or None, is it a warning, show it big). In a run: hero, day and goal
        (what's still to check is PopTracker's job - user, 2026-09-28). On the hero-select screen: the heroes you
        may play with (checks done / checks in logic), and a warning if the picked one is locked (user, 2026-09-29:
        "make it more obvious on the homescreen which heros are available")."""
        if not self.slot_data:  # owner, 2026-10-01: warn when there's no connection to the multiworld
            return (WRONG_VERSION if self.refused else NOT_CONNECTED), True, False
        goal = f"Goal {len(self.heroes_won())}/{self.setting('heroes_required')}"
        if self.run.get("active") and not self.on_menu:  # on the menu: no run details (handle_on_menu)
            hero, day, max_day = self.run["hero"], self.run.get("day", 1), self.setting("max_day")
            return f"{hero}: day {day}/{max_day} · {goal}{self.bypass_text()}", False, False
        if self.menu_hero and not self.run.get("active") and not self.board_open:  # a board up: no menu (a run
            # that doesn't count - Tournament, from before the seed - is still a board, review 2026-12-23)
            playable = [h for h in self.setting("heroes") if self.hero_unlocked(h)]
            lines = ["HEROES YOU CAN PLAY  (checks done / in logic)"] if playable else ["No hero unlocked yet"]
            for hero in playable:
                progress = self.hero_progress(hero)
                lines.append(f"   {hero}   {progress[0]} / {progress[1]}")
            lines.append(goal + self.bypass_text())
            if self.menu_hero not in HEROES:  # Random (or a hero newer than this apworld): it can roll a locked one
                return "\n".join([f"{self.menu_hero.upper()} can pick a locked hero (or one not in this multiworld) - "
                                   "pick a hero instead."] + lines), True, True
            if self.menu_hero not in playable:
                return "\n".join([f"{self.menu_hero.upper()} IS LOCKED - pick another hero."] + lines), True, True
            return "\n".join(lines), False, True
        # connected, game not showing a hero yet: keeps the box (and its Tracker button)
        return goal + self.bypass_text(), False, False

    def bypass_text(self) -> str:
        """The Lock Bypasses you have, always on the status line while there's at least one (user, 2026-09-30)."""
        ready = self.bypasses_ready()
        return f" · Lock Bypass{'es' if ready != 1 else ''}: {ready}" if ready > 0 else ""

    def update_status(self) -> None:
        self.update_deathlink_notice()
        if self.overlay:
            self.overlay.show_status(*self.status_line(), shields=self.shields_ready())
            self.overlay.show_menu(self.menu_data())
            self.overlay.show_tracker_data(self.tracker_data())

    def hero_counts(self, hero: str, states=None, locked=None) -> dict:
        """A hero's checks done / all and own cards unlocked / all: the menu's hero panel and the Tracker show the same
        numbers from here. states, locked: already worked out by the caller (check_states, locked_guids)."""
        states = self.check_states(hero) if states is None else states
        locked = self.locked_guids() if locked is None else locked
        cards = [c.guid for c in SHOP_CARDS if c.hero == hero]  # this hero's own cards (owner, 2026-10-01)
        return {"total": len(states), "done": sum(done for _, done, _ in states),
                "cards": len(cards), "cards_unlocked": sum(1 for g in cards if g not in locked)}

    def menu_data(self) -> Optional[dict]:
        """The menu's centre panel (owner, 2026-10-01): every hero in this multiworld with their checks, the one
        you picked, and a warning when it can't be played (locked, or Random, which can roll a locked one). None
        outside the menu (in a run, not connected, no hero picked yet)."""
        if not self.slot_data or self.run.get("active") or self.board_open or not self.menu_hero \
                or menu_hidden(self.memory):
            return None
        heroes, locked = [], self.locked_guids()
        for hero in hero_order():
            if hero not in self.setting("heroes"):
                continue
            heroes.append({"name": hero, "unlocked": self.hero_unlocked(hero), **self.hero_counts(hero, locked=locked)})
        prefs, note = self.hero_prefs, None
        if prefs and prefs.random:  # memory: Random is picked (the log only says the setting changed)
            picked = "Random"
            # Random rolls any hero not excluded (PlayerPreferences names them the game's way: "Hero8")
            excluded = {hero_of_code(h) for h in prefs.excluded}
            pool = [h for h in hero_order() if h not in excluded]
            risky = [h for h in pool if h not in self.setting("heroes") or not self.hero_unlocked(h)]
            if risky:
                warning = (f"RANDOM can pick {', '.join(risky)} - locked or not in this multiworld. Exclude "
                           f"{'it' if len(risky) == 1 else 'them'} from Random in character select, or pick a hero.")
            else:
                warning, note = None, "Random is on - it can only pick heroes you've unlocked."
        elif self.menu_hero not in HEROES:  # a name this apworld doesn't know (a hero added by a patch)
            picked, warning = self.menu_hero, f"{self.menu_hero.upper()} isn't part of this multiworld - pick another hero"
        else:
            picked = self.menu_hero
            warning = None if self.hero_unlocked(picked) else f"{picked.upper()} IS LOCKED - pick another hero"
        # hidden while any of the game's own screens is open over the menu (settings, stores, character select ...)
        return {"picked": picked, "warning": warning, "note": note, "heroes": heroes, "covered": bool(self.menu_layers),
                "won": len(self.heroes_won()), "required": self.setting("heroes_required"),
                "bypasses": self.bypasses_ready(), "shields": self.shields_ready()}

    def handle_hero_selected(self, event: HeroSelected) -> None:
        self.menu_hero = event.hero
        self.update_status()

    def handle_menu_hero(self, code: Optional[str]) -> None:
        """The hero on the main menu as memory shows it (Reader.menu_hero): the menu panel's source since patch
        1.0.13638 stopped logging picks. The log's pick (handle_hero_selected) stays as the second witness; None
        (not found yet, or not on the menu) changes nothing."""
        if code and hero_of_code(code) != self.menu_hero:
            self.menu_hero = hero_of_code(code)
            logger.info(f"Menu hero from memory: {code}", extra=FILE_ONLY)
            self.update_status()

    def print_status(self) -> None:
        if not self.slot_data:
            logger.info("Not connected.")
            return
        done = self.done()
        max_day = self.setting("max_day")
        for hero in self.setting("heroes"):
            days = sum(location_name_to_id[day_location(hero, d)] in done for d in range(1, max_day + 1))
            won = hero in self.heroes_won()
            lock = "unlocked" if self.hero_unlocked(hero) else "LOCKED"
            logger.info(f"{hero:12} {lock:9} days {days}/{max_day}  10 wins: {'yes' if won else 'no'}")
        logger.info(f"Goal: {len(self.heroes_won())}/{self.setting('heroes_required')} heroes with 10 wins")
        if self.run.get("active"):
            reason = self.blocked_reason()
            note = f" - CHECKS ARE BLOCKED {reason}" if reason else ""
            logger.info(f"Current run: {self.run['hero']} on day {self.run['day']}{note}")


# what the log says only while that run is being played (RunEnded isn't: a run that only ends needs no conceding)
IN_RUN_EVENTS = (DayReached, CardGained, CardSold, CardTransformed, FightStarted, EncounterEntered, MonsterFought,
                 PvPFought)


async def dispatch(ctx: BazaarContext, event) -> None:
    if ctx.run.get("day_offset") and not isinstance(event, RunStarted) and hasattr(event, "day"):
        # a run resumed after a game restart: the new log counts its days from 1 again
        event = dataclasses.replace(event, day=event.day + ctx.run["day_offset"])
    if ctx.run.get("before_seed") and not ctx.run.get("active") and isinstance(event, IN_RUN_EVENTS):
        ctx.wake_before_seed()
    if isinstance(event, RunStarted):
        ctx.handle_run_started(event)
    elif isinstance(event, HeroSelected):
        ctx.handle_hero_selected(event)
    elif isinstance(event, DayReached):
        await ctx.handle_day(event)
    elif isinstance(event, CardGained):
        ctx.handle_gain(event)
    elif isinstance(event, CardSold):
        ctx.handle_sold(event)
    elif isinstance(event, CardTransformed):
        ctx.handle_transform(event)
    elif isinstance(event, FightStarted):
        ctx.handle_fight(event)
    elif isinstance(event, EncounterEntered):
        ctx.current_event = event.guid
        ctx.judge_event(event)
        ctx.handle_encounter(event)
    elif isinstance(event, EncounterLeft):
        ctx.current_event = None
        ctx.handle_encounter_left()
    elif isinstance(event, MonsterFought):
        await ctx.handle_monster(event)
    elif isinstance(event, PvPFought):
        await ctx.handle_pvp(event)
    elif isinstance(event, RunEnded):
        await ctx.handle_run_end(event)
    elif isinstance(event, GameVersion):
        ctx.handle_version(event)
    elif isinstance(event, UnrecognizedRun):
        ctx.handle_unrecognized_run()


def read_events(path: str) -> list:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return LogParser(MERCHANT_DATA.keys()).feed_all(f)
    except OSError:
        return []


def run_left_open(path: str, saved: dict) -> bool:
    """Does the log at `path` (a previous game session) show the saved run started and never finished?"""
    if log_session(path) != saved.get("log"):
        return False
    events = read_events(path)
    started = [i for i, e in enumerate(events) if isinstance(e, RunStarted) and e.index == saved.get("run_index")]
    return bool(started) and not any(isinstance(e, (RunStarted, RunEnded)) for e in events[started[0] + 1:])


def missed(ctx: BazaarContext, past: list) -> list:
    """
    What the game logged while the client wasn't watching, as (game session, events) oldest first: the rest of the
    previous game session (if the game restarted meanwhile and Unity still keeps that log), then this one.
    It starts exactly where the client stopped (ctx.position), so nothing already judged is judged again.
    On a seed's first connection that's nothing: runs from before could predate the seed.
    """
    where = ctx.position
    if not where or not ctx.log_session:
        return []
    stopped_log, since = where["log"], (lambda events: events[where["events"]:])
    if stopped_log == ctx.log_session:
        return [(ctx.log_session, since(past))]
    earlier = []
    prev = os.path.join(os.path.dirname(ctx.log_path), PREV_LOG)
    if log_session(prev) == stopped_log:
        earlier = [(stopped_log, since(read_events(prev)))]
    else:
        ctx.event("The game restarted more than once while the client was closed: runs from the older game "
                  "session can't be read any more.", warning=True)
    return earlier + [(ctx.log_session, past)]


async def catch_up(ctx: BazaarContext, parser: LogParser, past: list) -> None:
    """
    Plays what the game logged while the client wasn't watching, in log order, so checks and blocks come out
    exactly as if it had been: runs that ended meanwhile quietly (no alerts, no late DeathLinks), the run in
    progress out loud. Events handled before (up to ctx.position) are never handled again.
    """
    session = ctx.log_session
    first = not (ctx.watched or ctx.position)  # this seed's first connection
    segments = missed(ctx, past)
    unseen = next((len(past) - len(events) for log, events in segments if log == session), len(past))
    run_start = max((i for i, e in enumerate(past) if isinstance(e, RunStarted)), default=None) \
        if parser.in_run else None
    if run_start is not None:  # the run going on now: memory knows its hero
        past[run_start] = ctx.with_run_facts(past[run_start])
    if run_start is None:
        loud = len(past)  # no run going: everything missed is quiet
    elif first:
        # a seed's first connection: the run in the log started before it and never counts (owner, 2026-10-15: "the
        # archipelago client should NEVER use a past run that was ran before the archipelago was launched"). Kept
        # silent until it's played or resumed: no concede warning while there's no active run (see wake_before_seed).
        loud = len(past)
        ctx.run = {"active": False, "before_seed": True, "hero": past[run_start].hero, "day": parser.day or 1,
                   "log": session, "run_index": past[run_start].index, "day_offset": 0}
    elif not segments or run_start >= unseen:
        loud = run_start  # a run the client never saw start: the whole run, out loud
    else:
        loud = unseen  # the run the client was already following: just what it missed
    ctx.quiet = True
    try:
        for ctx.log_session, events in segments:
            if ctx.log_session == session:
                events = past[unseen:loud]
            for event in events:
                await dispatch(ctx, event)
    finally:
        ctx.quiet = False
    ctx.log_session = session
    if session and ctx.watched.get("log") != session:  # nothing from before counts, but it's been seen now
        ctx.watched = {"log": session, "runs": parser.runs_started - parser.in_run}
    if run_start is None:
        picked = [e for e in past if isinstance(e, HeroSelected)]
        if picked:
            ctx.handle_hero_selected(picked[-1])
    else:
        resumed = loud > run_start or ctx.resumes(past[run_start])
        for event in past[loud:]:
            await dispatch(ctx, event)
        reason = ctx.blocked_reason()
        if not resumed and reason:
            # A run the client didn't see start (it was closed or disconnected) that is outside logic (locked hero
            # or locked cards) needs conceding - selling doesn't fix it (user 2026-09-30: "2 a"). Not a legal run,
            # so ending it never sends a DeathLink.
            ctx.run.update(counting=False, legal=False,
                           concede_reason="- THIS RUN WAS OUTSIDE LOGIC WHEN THE CLIENT STARTED: CONCEDE IT")
            ctx.event(f"Your {past[run_start].hero} run was already outside logic when the client started ({reason}). "
                      f"Concede it; no DeathLink will be sent.", warning=True)
            beep()
            ctx.update_block_banner()
    if session:
        ctx.position = {"log": session, "events": len(past)}
    ctx.save_state()


def count_event(ctx: BazaarContext) -> None:
    """One more event of the current game session handled (counted before it's handled, so its save includes it)."""
    if ctx.position.get("log") != ctx.log_session:
        ctx.position = {"log": ctx.log_session, "events": 0}
    ctx.position["events"] += 1


async def watch_log(ctx: BazaarContext) -> None:
    """Follow the game's log file and feed events to the context. Never stops on an error: it's logged, and the
    log is read again from the start (catch_up puts the state right)."""
    while not ctx.exit_event.is_set():
        if not ctx.slot_data:
            await asyncio.sleep(POLL_SECONDS)
            continue
        try:
            await asyncio.sleep(1)  # let the initial ReceivedItems arrive before judging unlocks
            ctx.restart_watcher = False
            if ctx.reader:  # a run already going gets its hero from memory (with_run_facts)
                try:
                    await asyncio.wait_for(ctx.first_look.wait(), FIRST_LOOK_WAIT)
                except asyncio.TimeoutError:
                    pass
            tailer, parser = LogTailer(ctx.log_path), LogParser(MERCHANT_DATA.keys())
            lines = tailer.read_new_lines() or []
            ctx.log_session = log_session(ctx.log_path)
            ctx.caught_up = False
            await catch_up(ctx, parser, parser.feed_all(lines))
            ctx.caught_up = True
            ctx.receive_traps()  # the ones that arrived while the log was being read
            while not ctx.exit_event.is_set() and ctx.slot_data and not ctx.restart_watcher:
                lines = tailer.read_new_lines()
                if lines is None:  # the game restarted and began a fresh log
                    parser, ctx.log_session = LogParser(MERCHANT_DATA.keys()), None
                    ctx.event("The Bazaar restarted, following the new log.")
                    continue
                if lines and not ctx.log_session:
                    ctx.log_session = log_session(ctx.log_path)
                handled = False
                for line in lines:
                    for event in parser.feed(line):
                        if isinstance(event, RunStarted):  # a run starting now: memory knows its hero
                            event = ctx.with_run_facts(event)
                        count_event(ctx)
                        await dispatch(ctx, event)
                        handled = True
                if handled:
                    ctx.save_state()  # the position too, even for events that changed nothing else
                    ctx.refresh_padlocks()  # a run that started or ended changes what may be padlocked
                await asyncio.sleep(POLL_SECONDS)
        except Exception:
            logger.exception("Error while following the game's log; reading it again")
            await asyncio.sleep(POLL_SECONDS)


def admin_relaunch(ctx: BazaarContext) -> tuple:
    """(program, parameters, folder) that start this client again through the Archipelago Launcher, connecting to
    the same server and slot. The password isn't passed (it would sit on a command line): the client asks for it."""
    import subprocess
    args = ["The Bazaar Client", "--"]
    if ctx.server_address:
        args += ["--connect", ctx.server_address]
    if ctx.auth:
        args += ["--name", ctx.auth]
    if ctx.log_path != default_log_path():
        args += ["--logpath", ctx.log_path]
    if not ctx.overlay:
        args.append("--no-overlay")
    if not ctx.shop_guide:
        args.append("--no-shop-guide")
    if not Utils.is_frozen():  # from source: python Launcher.py
        args.insert(0, Utils.local_path("Launcher.py"))
    return sys.executable, subprocess.list2cmdline(args), Utils.local_path()


def restart_as_admin(ctx: BazaarContext) -> bool:
    """Owner, 2026-10-07: "please just pretend the user hits 'yes' and ask for admin right away" (a Yes/No box first
    opened under the game, unseen). Windows' own permission prompt starts the client again as administrator. True when
    the new client was started (this one should then close); False if the player said no there."""
    import ctypes
    program, parameters, folder = admin_relaunch(ctx)
    return ctypes.windll.shell32.ShellExecuteW(None, "runas", program, parameters, folder, 1) > 32


def offers_due(before, ui, snapshot: Optional[Snapshot]) -> bool:
    """Read what's on offer now instead of at the next round: the game just started dealing or flipping new cards (their
    padlocks wait for the flip, and were up to a second late when the offers were read after it, 2026-11-12), or the
    last read had a card the game hadn't registered yet (the whole row waits for it, items_on_screen)."""
    started = lambda flag: bool(ui and getattr(ui, flag)) and not (before and getattr(before, flag))  # noqa: E731
    unknown = bool(snapshot and any(o.template is None for o in snapshot.offers))
    return started("dealing") or started("revealing") or unknown


async def watch_memory(ctx: BazaarContext) -> None:
    """Reads what's on offer from the game's memory a few times a second. If a check fails the reader stays off
    for this game session (no padlocks; the Item Guide still marks locked cards); it's only tried
    again when the game restarts (never re-engineered after a patch, owner 2026-09-30)."""
    reader, loop, said, asked_admin, said_tooltip = Reader(), asyncio.get_running_loop(), None, False, ""
    ctx.reader = reader  # the run's hero (with_run_facts)
    if ctx.overlay:  # padlocks follow moving cards from where they are this instant (overlay follower.py)
        ctx.overlay.positions = reader.positions
    search = None  # a memory search running on a worker thread (see below)
    while not ctx.exit_event.is_set():
        try:
            if not reader.attached():
                ctx.handle_snapshot(None)
                await loop.run_in_executor(None, reader.attach)
                ctx.first_look.set()
                logger.info("Memory reader: reading The Bazaar's shop.", extra=FILE_ONLY)
                said = None
            for _ in range(SNAPSHOT_EVERY):
                tick = time.perf_counter()
                before = ctx.board_ui
                ctx.handle_board_ui(reader.ui())  # a couple of milliseconds: fine on the event loop
                if reader.tooltip_note != said_tooltip:  # what a tooltip read found (2026-11-12: tooltips didn't fade
                    said_tooltip = reader.tooltip_note  # padlocks on the owner's other PC)
                    if said_tooltip:
                        logger.info(f"Tooltip read: {said_tooltip}", extra=FILE_ONLY)
                if offers_due(before, ctx.board_ui, ctx.memory):
                    break  # new cards are being dealt or flipped: what's on offer is read now, not up to 0.3 s later
                ctx.handle_board_open(reader.board_open())
                if not ctx.run.get("active") and not ctx.board_open:  # the menu's screens, every tick (no search)
                    layers = reader.menu_layers_now()
                    if layers is not None:
                        ctx.handle_menu_layers(layers)
                    ctx.handle_menu_hero(reader.menu_hero_now())
                # asyncio.sleep rounds up to Windows' ~15.6 ms tick (0.016 ran ~35 times a second, measured 2026-10-15);
                # time.sleep doesn't, so the wait is done on a worker thread
                await loop.run_in_executor(None, time.sleep, max(0.0, MEMORY_SECONDS - (time.perf_counter() - tick)))
            ctx.handle_snapshot(await loop.run_in_executor(None, reader.snapshot))
            ctx.handle_hero_prefs(reader.hero_prefs())
            if ctx.run.get("active") and ctx.run.get("hero") == UNKNOWN_HERO:  # memory wasn't ready at the start
                ctx.adopt_run_hero(reader.run_hero())
            # The memory searches (the settings gear, the menu's input manager: a few GB, 11 s measured 2026-11-12)
            # run beside the board reads, never instead of them - awaited, they froze every padlock for their whole
            # length at each run start (live test 2026-11-12). The ticks above read what they found.
            if search is None or search.done():
                if reader.gear_wanted():  # the settings gear's place, for the windows that get out of its way
                    search = loop.run_in_executor(None, reader.find_gear)
                elif not ctx.run.get("active") and not ctx.board_open:  # the menu's hero panel: its screens, its hero
                    search = loop.run_in_executor(None, lambda: (reader.menu_layers(), reader.menu_hero()))
                    search.add_done_callback(lambda done: done.cancelled() or done.exception() is not None
                                             or ctx.run.get("active") or ctx.handle_menu_layers(done.result()[0]))
        except ReaderOff as error:
            ctx.first_look.set()  # no game, still loading, or off: nothing to wait for
            reader.close()
            ctx.handle_snapshot(None)
            ctx.handle_board_ui(None)
            if str(error) != said:
                said = str(error)
                logger.info(f"Memory reader off: {error}", extra=FILE_ONLY)
                if isinstance(error, NeedsAdmin):
                    if not asked_admin:
                        asked_admin = True
                        if await loop.run_in_executor(None, restart_as_admin, ctx):
                            if ctx.ui:  # the administrator client takes over; close this one like /exit does
                                ctx.ui.stop()
                            ctx.exit_event.set()
                            return
                    ctx.event("The Bazaar runs as administrator, so the client can't read it: it can't tell which hero "
                              "a run is with (since patch 1.0.13638 only the game's memory says), so runs can't count, "
                              "and locked cards on offer get no padlocks. Start the Archipelago Launcher as "
                              "administrator.", warning=True)
                elif not isinstance(error, NotReady):
                    ctx.event(f"The memory reader turned itself off ({error}), probably after a game patch. Until "
                              f"it's back the client can't tell which hero a run is with, so runs can't count, and "
                              f"locked cards on offer get no padlocks (the Item Guide still marks them).",
                              warning=True)
            if isinstance(error, NotReady):
                await asyncio.sleep(MEMORY_RETRY[0])
            else:  # wait for this game session to end before trying again
                session = game_pid()
                while not ctx.exit_event.is_set() and session and game_pid() == session:
                    await asyncio.sleep(MEMORY_RETRY[1])
        except Exception:
            logger.exception("Memory reader error; trying again")
            ctx.first_look.set()
            reader.close()
            ctx.handle_snapshot(None)
            await asyncio.sleep(MEMORY_RETRY[1])


def write_state(path: str, key: str, entry: str) -> None:
    """One seed's saved state into the client's state file (on STATE_WRITER): the file is read and merged each time,
    so two clients on one PC never overwrite each other's seeds."""
    try:
        try:
            with open(path, encoding="utf-8") as f:
                everything = json.load(f)
        except (FileNotFoundError, ValueError):
            everything = {}
        everything[key] = json.loads(entry)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(everything, f, indent=1)
        os.replace(path + ".tmp", path)  # a crash mid-write can't corrupt it (that would re-fire every Sell Trap)
    except OSError:
        logger.exception("Couldn't save the client's state")


async def freeze_startup_objects() -> None:
    """Python's garbage collector stopped the whole client - padlocks, overlay, everything - for ~150 ms each time
    it rescanned the ~390,000 objects loaded at start (the game data, Archipelago), none of which ever go away
    (measured 2026-11-12; the session's slowest reads, 100-246 ms, line up with it). Once start-up has settled they
    are set aside (gc.freeze): a full collection then takes ~0 ms. Start-up garbage is collected first."""
    await asyncio.sleep(GC_FREEZE_AFTER)
    gc.collect()
    gc.freeze()


PROCESS_POWER_THROTTLING = 4  # PROCESS_INFORMATION_CLASS.ProcessPowerThrottling
THROTTLE_SPEED, THROTTLE_TIMERS = 0x1, 0x4  # PROCESS_POWER_THROTTLING_EXECUTION_SPEED / _IGNORE_TIMER_RESOLUTION


def bring_to_front() -> None:
    """The client's window comes to the front when it opens (owner 2026-11-30: it opened behind the Archipelago
    launcher - "it doesnt even look like it opens right now"). Only our own window is touched; the log says whether
    Windows let it (it may refuse a program that isn't in front; UNVERIFIED which happens on the owner's PCs)."""
    try:
        from kivy.core.window import Window
        Window.raise_window()
        if sys.platform != "win32":
            return
        import ctypes
        hwnd = Window.get_window_info().window
        user32 = ctypes.windll.user32
        user32.SetForegroundWindow(ctypes.c_void_p(hwnd))
        front = user32.GetForegroundWindow() == hwnd
        logger.info(f"Client window brought to the front: {'yes' if front else 'no (Windows refused)'}",
                    extra=FILE_ONLY)
    except Exception as error:  # never stops the client from opening
        logger.info(f"Client window not brought to the front: {error!r}", extra=FILE_ONLY)


def keep_timers_sharp(ctypes) -> bool:
    """Windows 11 drops a process's 1 ms timers, and may slow it down, while its window is hidden (occluded or
    minimised; Microsoft's timeBeginPeriod and SetProcessInformation docs, read 2026-11-12) - and this client's
    window sits behind the game the whole time it's played. Its padlocks then moved 8-59 times a second, unevenly
    (measured 2026-11-12; owner: "jittery"). Opting out of both, documented by Microsoft for exactly this, keeps the
    timers this client asked for. Costs no CPU of its own: the client still sleeps between reads."""
    class PowerThrottling(ctypes.Structure):  # PROCESS_POWER_THROTTLING_STATE
        _fields_ = [("Version", ctypes.c_ulong), ("ControlMask", ctypes.c_ulong), ("StateMask", ctypes.c_ulong)]

    state = PowerThrottling(1, THROTTLE_SPEED | THROTTLE_TIMERS, 0)  # 1: PROCESS_POWER_THROTTLING_CURRENT_VERSION
    kernel = ctypes.windll.kernel32
    this = ctypes.c_void_p(-1)  # GetCurrentProcess's handle, full width (a bare -1 goes over as 32 bits)
    return bool(kernel.SetProcessInformation(this, PROCESS_POWER_THROTTLING,
                                             ctypes.byref(state), ctypes.sizeof(state)))


async def main(args) -> None:
    if sys.platform == "win32":
        # 1 ms timers for this client: Windows rounds every timer up to its ~15.6 ms tick otherwise, and the padlocks
        # follow their cards 60 times a second (overlay.HOVER_MS; owner 2026-10-15: they looked ~20 fps). Only this
        # process, until it exits (Windows 10 2004+).
        import ctypes
        ctypes.windll.winmm.timeBeginPeriod(1)
        keep_timers_sharp(ctypes)
    ctx = BazaarContext(args.connect, args.password)
    ctx.auth = args.name
    if args.logpath:
        ctx.log_path = args.logpath
    ctx.shop_guide = not args.no_shop_guide
    if not args.no_overlay:
        from .overlay import Overlay
        ctx.overlay = Overlay(art_cache_dir=Utils.cache_path("bazaar_card_art") if ctx.shop_guide else None,
                              guide_file=Utils.user_path("bazaar_shop_guide.json"),
                              overlay_file=Utils.user_path("bazaar_overlay.json"))
        loop = asyncio.get_running_loop()  # the button lives in the overlay's thread; the bypass is used here
        ctx.overlay.on_bypass = lambda guid: loop.call_soon_threadsafe(ctx.use_bypass, guid)
    ctx.server_task = asyncio.create_task(server_loop(ctx), name="server loop")
    if ctx.overlay:
        # the windows start in their own thread; wait until they're up (or known not to come up)
        await asyncio.get_running_loop().run_in_executor(None, ctx.overlay.ready.wait, 10)
        if not ctx.overlay.available:
            logger.warning("The alert window can't open on this PC (tkinter is missing). Warnings still show here.")
        ctx.update_status()  # "not connected" until the connection is made
    watcher = asyncio.create_task(watch_log(ctx), name="log watcher")
    # always on (owner, 2026-10-01: "a cornerstone for how the archipelago client will work"); Windows-only, like
    # the game. If a check fails it turns itself off and the client carries on from the log (see watch_memory).
    memory = asyncio.create_task(watch_memory(ctx), name="memory reader") if sys.platform == "win32" else None
    asyncio.create_task(freeze_startup_objects(), name="gc freeze")
    if gui_enabled:
        ctx.run_gui()
    ctx.run_cli()
    await ctx.exit_event.wait()
    watcher.cancel()
    if memory:
        memory.cancel()
    if ctx.overlay:
        ctx.overlay.close()
    await ctx.shutdown()
    STATE_WRITER.shutdown(wait=True)  # the last saves reach the disk before the client goes


def launch_client(*args: str) -> None:
    import colorama
    Utils.init_logging("BazaarClient", exception_logger="Client")
    parser = get_base_parser(description="The Bazaar Archipelago client.")
    parser.add_argument("--name", default=None, help="Slot name to connect as.")
    parser.add_argument("--logpath", default=None, help="Path to The Bazaar's Player.log.")
    parser.add_argument("--no-overlay", action="store_true", help="Don't show alerts in a window above the game.")
    parser.add_argument("--no-shop-guide", action="store_true",
                        help="Don't open the Item Guide window (card pictures of what a merchant can sell).")
    parser.add_argument("url", nargs="?", help="Archipelago connection url")
    parsed = handle_url_arg(parser.parse_args(args), parser=parser)
    colorama.just_fix_windows_console()
    asyncio.run(main(parsed))
    colorama.deinit()
