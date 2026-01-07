from __future__ import annotations

import os
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

JSONDict = Dict[str, Any]


# =============================
# Helpers
# =============================
def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _fmt_mmss(seconds: Optional[int]) -> str:
    if seconds is None:
        return "??:??"
    if seconds < 0:
        seconds = abs(seconds)
        m = seconds // 60
        s = seconds % 60
        return f"-{m:02d}:{s:02d}"
    m = seconds // 60
    s = seconds % 60
    return f"{m:02d}:{s:02d}"


def _get(obj: Any, path: Sequence[str], default: Any = None) -> Any:
    """
    Safe getter for both dict payloads and dota2gsipy GameState-like objects.
    """
    cur = obj
    for key in path:
        if cur is None:
            return default
        if isinstance(cur, dict):
            cur = cur.get(key)
        else:
            if hasattr(cur, key):
                cur = getattr(cur, key)
            elif hasattr(cur, "get"):
                try:
                    cur = cur.get(key)  # type: ignore[call-arg]
                except Exception:
                    return default
            else:
                return default
    return default if cur is None else cur


def _int_or_none(v: Any) -> Optional[int]:
    try:
        if v is None:
            return None
        return int(v)
    except Exception:
        return None


def _extract_int_with_prev(gs: Any, path: Sequence[str]) -> Optional[int]:
    v = _int_or_none(_get(gs, path))
    if v is not None:
        return v
    return _int_or_none(_get(gs, ["previously", *path]))


def _sum_item_cost(items: Any) -> Optional[int]:
    if not isinstance(items, dict):
        return None
    total = 0
    found = False
    for item in items.values():
        if not isinstance(item, dict):
            continue
        cost = _int_or_none(item.get("cost"))
        if cost is None:
            continue
        total += cost
        found = True
    return total if found else None


# =============================
# dota2gsipy integration (best-effort)
# =============================
# dota2gsipy adapter intentionally disabled. We rely on raw GSI JSON payloads.


# =============================
# Rules
# =============================
PICK_HEROES = {
    "npc_dota_hero_puck": "Пикнул Puck",
    "npc_dota_hero_nevermore": "Пикнул SF",
    "npc_dota_hero_lina": "Пикнул Lina",
    "npc_dota_hero_void_spirit": "Пикнул Void Spirit",
}

TWO_HOURS_SECONDS = 2 * 60 * 60

NW_10K = 10_000
NW_40K = 40_000
NW_10K_DEADLINE = 11 * 60  # 11 minutes

LH_PER_MIN_TARGET = 10.0

CHECKLIST_KILLS = 20
CHECKLIST_ASSISTS = 40
CHECKLIST_HERO_DAMAGE = 100_000


def _kill_label(multikill_count: int, game_time: Optional[int]) -> Optional[str]:
    if multikill_count < 2:
        return None

    # Special: "Rampage before the game starts"
    if multikill_count >= 5 and (game_time is not None and game_time <= 0):
        return "Рампага до начала игры"

    mapping = {
        2: "Дабл килл",
        3: "Трипл килл",
        4: "Ультра килл",
        5: "Рампага",
    }
    if multikill_count >= 5:
        return mapping[5]
    return mapping.get(multikill_count)


def _can_announce_hero_pick(game_state: Any) -> bool:
    if not isinstance(game_state, str):
        return False
    gs = game_state.upper()
    return gs in {
        "DOTA_GAMERULES_STATE_TEAM_SHOWCASE",
        "DOTA_GAMERULES_STATE_PRE_GAME",
        "DOTA_GAMERULES_STATE_GAME_IN_PROGRESS",
    }


# =============================
# State
# =============================
@dataclass
class MatchState:
    match_seq: int = 0
    match_id: Optional[int] = None
    started_at_wall: float = 0.0
    last_packet_wall: float = 0.0

    last_game_time: Optional[int] = None          # may be negative pre-horn
    max_game_time_nonneg: int = 0                 # for duration checks

    hero_name: Optional[str] = None
    hero_pick_sent: bool = False

    last_kills: Optional[int] = None
    first_kill_sent: bool = False
    first_blood_claimed: Optional[int] = None

    last_kill_game_time: Optional[int] = None
    multikill_count: int = 0
    multikill_max_announced: int = 1

    nw_10k_before_11_sent: bool = False
    nw_40k_sent: bool = False
    lh_per_min_10_sent: bool = False
    two_hours_sent: bool = False

    deaths: Optional[int] = None
    assists: Optional[int] = None
    hero_damage: Optional[int] = None
    last_hits: Optional[int] = None
    net_worth: Optional[int] = None
    lh_timestamps: List[int] = None


# =============================
# Engine
# =============================
class EventEngine:
    """
    main.py expects:
        instant, endgame = engine.process(payload)
        watchdog_msgs = engine.tick_watchdog()

    Engine returns strings; sending to Telegram is done elsewhere.
    """

    def __init__(
        self,
        *,
        multikill_window: int = 18,
        stale_after_seconds: float = 20.0,
        min_duration_for_auto_end: float = 5.0,
    ) -> None:
        self.multikill_window = int(multikill_window)
        self.stale_after_seconds = float(stale_after_seconds)
        self.min_duration_for_auto_end = float(min_duration_for_auto_end)

        self._debug = os.getenv("ENGINE_DEBUG", "0") == "1"

        self._active: bool = False
        self._state = MatchState()
        self._last_ended_match_id: Optional[int] = None
        self._last_end_was_post_game: bool = False

    # -----------------------------
    # Public API
    # -----------------------------
    def process(self, payload: JSONDict) -> Tuple[List[str], List[str]]:
        gs = payload
        now = time.time()
        self._state.last_packet_wall = now

        game_state = _get(gs, ["map", "game_state"])
        match_id = _int_or_none(_get(gs, ["map", "matchid"]))
        server_steamid = _int_or_none(_get(gs, ["map", "server_steamid"]))

        clock_time_i = _int_or_none(_get(gs, ["map", "clock_time"]))
        game_time_i = _int_or_none(_get(gs, ["map", "game_time"]))
        if game_time_i is None:
            game_time_i = _int_or_none(_get(gs, ["map", "clock_time"]))
        display_time_i = clock_time_i if clock_time_i is not None else game_time_i

        # update time stats
        if game_time_i is not None:
            self._state.last_game_time = game_time_i
            if game_time_i >= 0:
                self._state.max_game_time_nonneg = max(self._state.max_game_time_nonneg, game_time_i)

        instant: List[str] = []
        endgame: List[str] = []

        # Start detection (ONLY for non-local matches)
        if self._debug:
            print(
                "ENGINE_START_CHECK",
                "active=",
                self._active,
                "gs=",
                game_state,
                "mid=",
                match_id,
                "steamid=",
                server_steamid,
                "t=",
                game_time_i,
            )
        if self._should_start_match(game_state, match_id, server_steamid, game_time_i):
            if self._debug:
                print("ENGINE_START_MATCH", "mid=", match_id, "t=", game_time_i)
            instant.extend(self._start_match(match_id=match_id, game_time=game_time_i))
            self._active = True

        if not self._active:
            return instant, endgame

        # match_id changed => end old, start new
        if match_id is not None and self._state.match_id is not None and match_id != self._state.match_id:
            endgame.extend(self._end_with_checklist(reason=f"сменился match_id {self._state.match_id} -> {match_id}", auto=True))
            self._reset_after_end(keep_seq=True)

            if self._should_start_match(game_state, match_id, server_steamid, game_time_i):
                instant.extend(self._start_match(match_id=match_id, game_time=game_time_i))
                self._active = True

        # refresh cached stats (kills handled separately to detect deltas)
        prev_last_hits = self._state.last_hits
        self._update_cached_stats(gs)

        # End-of-match
        if isinstance(game_state, str) and game_state.upper().endswith("POST_GAME"):
            endgame.extend(self._end_with_checklist(reason="POST_GAME", auto=False))
            self._last_ended_match_id = self._state.match_id
            self._last_end_was_post_game = True
            self._reset_after_end(keep_seq=True)
            return instant, endgame

        # -----------------------------
        # Instant events
        # -----------------------------

        # Picked hero (ONLY these 4 heroes) - after global pick stage
        hero_name = _get(gs, ["hero", "name"])
        if (
            isinstance(hero_name, str)
            and hero_name
            and (not self._state.hero_pick_sent)
            and _can_announce_hero_pick(game_state)
        ):
            self._state.hero_name = hero_name
            ru_msg = PICK_HEROES.get(hero_name)
            if ru_msg:
                self._state.hero_pick_sent = True
                instant.append(f'✅ Сработало событие "{ru_msg}" | t={_fmt_mmss(display_time_i)} | {_now_str()}')

        # Your kills / multi-kill
        fb_claimed = (
            _extract_int_with_prev(gs, ["map", "firstblood_claimed"])
            or _extract_int_with_prev(gs, ["map", "first_blood"])
            or _extract_int_with_prev(gs, ["map", "firstblood"])
        )
        if fb_claimed is None:
            fb_claimed = self._state.first_blood_claimed
        self._state.first_blood_claimed = fb_claimed

        kills = self._extract_int(gs, [["player", "kills"], ["hero", "kills"]])
        if kills is not None:
            if self._state.last_kills is None:
                self._state.last_kills = kills
            elif kills > self._state.last_kills:
                delta = kills - self._state.last_kills
                self._state.last_kills = kills

                if (
                    not self._state.first_kill_sent
                    and fb_claimed is not None
                    and fb_claimed == 0
                ):
                    self._state.first_kill_sent = True
                    instant.append(f'✅ Сработало событие "Первое убийство (FB)" | t={_fmt_mmss(display_time_i)} | {_now_str()}')

                for _ in range(delta):
                    label = self._on_kill(game_time_i)
                    if label:
                        instant.append(f'✅ Сработало событие "{label}" | t={_fmt_mmss(display_time_i)} | {_now_str()}')

        # Net worth milestones
        nw = self._state.net_worth
        if nw is not None and game_time_i is not None:
            if (not self._state.nw_10k_before_11_sent) and (nw >= NW_10K) and (game_time_i >= 0) and (game_time_i <= NW_10K_DEADLINE):
                self._state.nw_10k_before_11_sent = True
                instant.append(f'✅ Сработало событие "Net worth 10k до 11 минуты" | t={_fmt_mmss(display_time_i)} | {_now_str()}')

            if (not self._state.nw_40k_sent) and (nw >= NW_40K):
                self._state.nw_40k_sent = True
                instant.append(f'✅ Сработало событие "Net worth 40k" | t={_fmt_mmss(display_time_i)} | {_now_str()}')

        # 10 LH in last 60 seconds (one time)
        if (not self._state.lh_per_min_10_sent) and (display_time_i is not None):
            if self._state.lh_timestamps is None:
                self._state.lh_timestamps = []
            if prev_last_hits is not None and self._state.last_hits is not None:
                delta_lh = self._state.last_hits - prev_last_hits
                if delta_lh > 0:
                    self._state.lh_timestamps.extend([display_time_i] * delta_lh)
            cutoff = display_time_i - 60
            self._state.lh_timestamps = [t for t in self._state.lh_timestamps if t >= cutoff]
            if len(self._state.lh_timestamps) >= 10:
                self._state.lh_per_min_10_sent = True
                instant.append(f'✅ Сработало событие "10 LH/min" | t={_fmt_mmss(display_time_i)} | {_now_str()}')

        # Game 2 hours+
        if (not self._state.two_hours_sent) and (self._state.max_game_time_nonneg >= TWO_HOURS_SECONDS):
            self._state.two_hours_sent = True
            instant.append(f'✅ Сработало событие "Игра 2 часа+" | t={_fmt_mmss(self._state.max_game_time_nonneg)} | {_now_str()}')

        return instant, endgame

    def tick_watchdog(self) -> List[str]:
        if not self._active:
            return []

        now = time.time()
        silence = now - self._state.last_packet_wall
        if silence < self.stale_after_seconds:
            return []

        if self._state.max_game_time_nonneg < self.min_duration_for_auto_end:
            return []

        msgs = self._end_with_checklist(reason=f"нет GSI пакетов {int(silence)}", auto=True)
        self._last_end_was_post_game = False
        self._reset_after_end(keep_seq=True)
        return msgs

    # -----------------------------
    # Internals
    # -----------------------------
    def _is_local_server_match(self, match_id: Optional[int], server_steamid: Optional[int]) -> bool:
        """
        Heuristic: local lobbies often have matchid=0 / missing AND server_steamid=0 / missing.
        We treat the match as "online" if at least one of them is a positive integer.
        """
        if (match_id is not None and match_id > 0) or (server_steamid is not None and server_steamid > 0):
            return False
        return True

    def _should_start_match(
        self,
        game_state: Any,
        match_id: Optional[int],
        server_steamid: Optional[int],
        game_time: Optional[int],
    ) -> bool:
        if self._active:
            return False
        if game_time is None:
            return False
        if self._last_end_was_post_game and match_id is not None and match_id == self._last_ended_match_id:
            return False

        # don't count local server games
        if self._is_local_server_match(match_id, server_steamid):
            return False

        if not isinstance(game_state, str):
            return False

        gs = game_state.upper()
        if gs.endswith("POST_GAME"):
            return False

        allowed = {
            "DOTA_GAMERULES_STATE_HERO_SELECTION",
            "DOTA_GAMERULES_STATE_STRATEGY_TIME",
            "DOTA_GAMERULES_STATE_TEAM_SHOWCASE",
            "DOTA_GAMERULES_STATE_PRE_GAME",
            "DOTA_GAMERULES_STATE_GAME_IN_PROGRESS",
        }
        if gs in allowed:
            return True
        if gs.endswith("GAME_IN_PROGRESS") or gs.endswith("PRE_GAME"):
            return True
        return False

    def _start_match(self, *, match_id: Optional[int], game_time: Optional[int]) -> List[str]:
        self._state.match_seq += 1
        self._state.match_id = match_id
        self._state.started_at_wall = time.time()
        self._state.last_packet_wall = self._state.started_at_wall
        if match_id is not None and match_id != self._last_ended_match_id:
            self._last_end_was_post_game = False

        self._state.last_game_time = game_time
        self._state.max_game_time_nonneg = 0

        # reset flags
        self._state.hero_name = None
        self._state.hero_pick_sent = False

        self._state.last_kills = None
        self._state.first_kill_sent = False
        self._state.first_blood_claimed = None

        self._state.last_kill_game_time = None
        self._state.multikill_count = 0
        self._state.multikill_max_announced = 1

        self._state.nw_10k_before_11_sent = False
        self._state.nw_40k_sent = False
        self._state.lh_per_min_10_sent = False
        self._state.two_hours_sent = False

        self._state.deaths = None
        self._state.assists = None
        self._state.hero_damage = None
        self._state.last_hits = None
        self._state.net_worth = None
        self._state.lh_timestamps = []

        mid = f"(match_id={match_id})" if match_id else ""
        return [f"🎮 Начало игры №{self._state.match_seq} {mid} — {_now_str()}".replace("  ", " ").strip()]

    def _reset_after_end(self, *, keep_seq: bool) -> None:
        seq = self._state.match_seq if keep_seq else 0
        self._active = False
        self._state = MatchState(match_seq=seq)

    def _end_with_checklist(self, *, reason: str, auto: bool) -> List[str]:
        end_msg = self._end_match(reason=reason, auto=auto)
        checklist_msg = self._build_checklist_message()
        return [m for m in [end_msg, checklist_msg] if m]

    def _end_match(self, *, reason: str, auto: bool) -> str:
        mid = f"(match_id={self._state.match_id})" if self._state.match_id else ""
        auto_txt = f"(авто: {reason})" if auto else "(авто: нет)"
        return f"🏁 Конец игры №{self._state.match_seq} {mid} — {_now_str()} {auto_txt}".replace("  ", " ").strip()

    def _build_checklist_message(self) -> str:
        dur = self._state.max_game_time_nonneg
        if dur <= 0:
            return ""

        deaths = self._state.deaths
        kills = self._state.last_kills
        assists = self._state.assists
        hero_dmg = self._state.hero_damage

        def mark(ok: bool) -> str:
            return "✅" if ok else "❌"

        lines: List[str] = []
        lines.append(f"📋 Чеклист игры №{self._state.match_seq} (длительность: {_fmt_mmss(dur)})")

        lines.append(f"0 deaths — {mark(deaths == 0) if deaths is not None else '❓'}" + (f" (deaths={deaths})" if deaths is not None else " (нет данных)"))
        lines.append(f"20+ kills — {mark(kills >= CHECKLIST_KILLS) if kills is not None else '❓'}" + (f" (kills={kills})" if kills is not None else " (нет данных)"))
        lines.append(f"40+ assists — {mark(assists >= CHECKLIST_ASSISTS) if assists is not None else '❓'}" + (f" (assists={assists})" if assists is not None else " (нет данных)"))
        lines.append(f"100k+ hero damage — {mark(hero_dmg >= CHECKLIST_HERO_DAMAGE) if hero_dmg is not None else '❓'}" + (f" (hero_damage={hero_dmg})" if hero_dmg is not None else " (нет данных)"))

        lines.append(f"длительность <20 — {mark(dur < 20 * 60)}")
        lines.append(f"длительность <15 — {mark(dur < 15 * 60)}")
        lines.append(f"длительность <10 — {mark(dur < 10 * 60)}")

        return "\n".join(lines)

    def _extract_int(self, gs: Any, paths: List[List[str]]) -> Optional[int]:
        for path in paths:
            iv = _int_or_none(_get(gs, path))
            if iv is not None:
                return iv
        return None

    def _update_cached_stats(self, gs: Any) -> None:
        self._state.deaths = (
            _extract_int_with_prev(gs, ["player", "deaths"])
            or _extract_int_with_prev(gs, ["hero", "deaths"])
        )
        self._state.assists = (
            _extract_int_with_prev(gs, ["player", "assists"])
            or _extract_int_with_prev(gs, ["hero", "assists"])
        )
        self._state.hero_damage = (
            _extract_int_with_prev(gs, ["player", "hero_damage"])
            or _extract_int_with_prev(gs, ["player", "herodamage"])
            or _extract_int_with_prev(gs, ["hero", "hero_damage"])
        )

        self._state.last_hits = (
            _extract_int_with_prev(gs, ["player", "last_hits"])
            or _extract_int_with_prev(gs, ["player", "lh"])
            or _extract_int_with_prev(gs, ["player", "last_hits_total"])
            or _extract_int_with_prev(gs, ["player", "lh_total"])
            or _extract_int_with_prev(gs, ["hero", "last_hits"])
            or _extract_int_with_prev(gs, ["hero", "lasthits"])
            or _extract_int_with_prev(gs, ["hero", "last_hits_total"])
        )
        net_worth = (
            _extract_int_with_prev(gs, ["player", "net_worth"])
            or _extract_int_with_prev(gs, ["player", "networth"])
            or _extract_int_with_prev(gs, ["player", "total_net_worth"])
            or _extract_int_with_prev(gs, ["player", "net_worth_total"])
            or _extract_int_with_prev(gs, ["hero", "net_worth"])
            or _extract_int_with_prev(gs, ["hero", "networth"])
        )
        if net_worth is None:
            gold_total = _extract_int_with_prev(gs, ["player", "gold"])
            if gold_total is None:
                reliable = (
                    _extract_int_with_prev(gs, ["player", "gold_reliable"])
                    or _extract_int_with_prev(gs, ["player", "reliable_gold"])
                    or _extract_int_with_prev(gs, ["player", "reliable"])
                    or 0
                )
                unreliable = (
                    _extract_int_with_prev(gs, ["player", "gold_unreliable"])
                    or _extract_int_with_prev(gs, ["player", "unreliable_gold"])
                    or _extract_int_with_prev(gs, ["player", "unreliable"])
                    or 0
                )
                gold_total = reliable + unreliable
            item_cost = _sum_item_cost(_get(gs, ["items"]))
            if item_cost is None:
                item_cost = _sum_item_cost(_get(gs, ["previously", "items"]))
            if gold_total is not None or item_cost is not None:
                net_worth = (gold_total or 0) + (item_cost or 0)
        self._state.net_worth = net_worth

        # kills are handled in the main loop to preserve delta-based events

    def _on_kill(self, game_time: Optional[int]) -> Optional[str]:
        if game_time is None:
            return None

        last_t = self._state.last_kill_game_time
        if last_t is None or (game_time - last_t) > self.multikill_window:
            self._state.multikill_count = 1
            self._state.multikill_max_announced = 1
        else:
            self._state.multikill_count += 1

        self._state.last_kill_game_time = game_time

        label = _kill_label(self._state.multikill_count, game_time)
        if label is None:
            return None

        if self._state.multikill_count > self._state.multikill_max_announced:
            self._state.multikill_max_announced = self._state.multikill_count
            return label

        return None
