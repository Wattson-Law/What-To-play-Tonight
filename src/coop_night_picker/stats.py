"""Recommendation quality, measured from the group votes the KOOK bot logs.

Every list the bot shows in a channel gets a vote card, and every vote lands in its
scope's ``vote_log`` (see state_store), whether a game won or not. That log answers the
questions that matter when tuning the engine:

* 选中率: how many game nights ended with the group picking one of our games, and how
  many of the lists we showed won a vote;
* 换一批: how often the group asked for another batch (换一批, or a "不好玩" that brought a
  new list), and how many lists they looked at before settling on a game;
* 名次: which rank won (rank 1 winning most of the time means the ranking matches taste);
* turnout, silent votes and follow-through (a pick later marked 玩过).

A night is one scope's votes on one Beijing evening. Anything before 06:00 belongs to the
evening before, so a session that runs past midnight still counts once. Lists shown in DMs,
or while voting is off, open no vote and are not counted here.
"""
from __future__ import annotations

import datetime as _dt
import time
from collections import Counter
from typing import Any, Iterable, Mapping

BEIJING = _dt.timezone(_dt.timedelta(hours=8))
NIGHT_ROLLOVER_HOURS = 6
REROLL_TRIGGERS = frozenset({"reroll", "feedback"})
TRIGGER_KEYS = ("fresh", "reroll", "feedback", "unknown")
TOP_PICKS = 3


def night_of(ts: float) -> str:
    """The Beijing evening a timestamp belongs to, as YYYY-MM-DD (before 06:00 counts as the evening before)."""
    local = _dt.datetime.fromtimestamp(float(ts), BEIJING) - _dt.timedelta(hours=NIGHT_ROLLOVER_HOURS)
    return local.date().isoformat()


def _ratio(part: int, whole: int) -> float | None:
    return round(part / whole, 4) if whole else None


def _mean(values: list[int]) -> float | None:
    return round(sum(values) / len(values), 2) if values else None


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _opened(entry: dict[str, Any]) -> float:
    return _num(entry.get("opened_at"), _num(entry.get("at")))


def compute(
    vote_logs: Mapping[str, Iterable[dict[str, Any]]],
    records: Mapping[str, Iterable[dict[str, Any]]] | None = None,
    *,
    days: float | None = 30,
    now: float | None = None,
) -> dict[str, Any]:
    """Stats over the votes opened in the last ``days`` (None or 0: everything kept).

    ``vote_logs`` and ``records`` map a scope to its normalized ``vote_log`` and records,
    as state_store.normalize_state leaves them. Rates are None when there is nothing to
    divide by, so "no data" never reads as 0%.
    """
    now = time.time() if now is None else float(now)
    since = now - float(days) * 86400.0 if days else None
    records = records or {}

    lists = picks = ties = silent = followed = first_list = declared = 0
    triggers: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    ranks: Counter[int] = Counter()
    voters: list[int] = []
    lists_to_pick: list[int] = []
    nights: dict[tuple[str, str], bool] = {}
    picked_games: Counter[int] = Counter()
    names: dict[int, str] = {}
    scopes_seen: set[str] = set()

    for scope, entries in vote_logs.items():
        scope_records = [r for r in records.get(scope) or [] if isinstance(r, dict)]
        played_at: dict[int, float] = {}
        for rec in scope_records:
            appid = rec.get("appid")
            if not str(appid).isdigit():
                continue
            if rec.get("name"):
                names.setdefault(int(appid), str(rec["name"]))
            if rec.get("status") == "played":
                played_at[int(appid)] = _num(rec.get("updated_at"))

        ordered = sorted((e for e in entries or [] if isinstance(e, dict)), key=lambda e: (_opened(e), str(e.get("id"))))
        night = None
        since_pick = 0  # lists shown tonight since the last pick: the lists this decision took
        for entry in ordered:
            opened = _opened(entry)
            if since is not None and opened < since:
                continue
            scopes_seen.add(scope)
            if night_of(opened) != night:
                night = night_of(opened)
                since_pick = 0
            nights.setdefault((scope, night), False)
            lists += 1
            since_pick += 1
            trigger = str(entry.get("trigger") or "")
            triggers[trigger if trigger in TRIGGER_KEYS else "unknown"] += 1
            reason = str(entry.get("reason") or "unknown")
            reasons[reason] += 1
            if reason != "superseded":  # a superseded card had no chance to finish
                count = max(0, int(_num(entry.get("voters"))))
                voters.append(count)
                silent += count == 0

            winner = entry.get("winner")
            if winner is None or not str(winner).isdigit():
                continue
            winner = int(winner)
            picks += 1
            declared += reason == "declared"  # the group named it in chat ("就玩第2个")
            nights[(scope, night)] = True
            candidates = [int(c) for c in entry.get("candidates") or [] if str(c).isdigit()]
            rank = entry.get("rank") or (candidates.index(winner) + 1 if winner in candidates else None)
            if rank:
                ranks[int(rank)] += 1
            ties += bool(entry.get("tie"))
            lists_to_pick.append(since_pick)
            first_list += since_pick == 1
            since_pick = 0
            picked_games[winner] += 1
            if played_at.get(winner, -1.0) >= _num(entry.get("at"), opened):
                followed += 1

    rerolls = sum(triggers[t] for t in REROLL_TRIGGERS)
    night_count = len(nights)
    nights_with_pick = sum(nights.values())
    return {
        "days": float(days) if days else None,
        "since": since,
        "scopes": len(scopes_seen),
        "lists": lists,
        "triggers": {key: triggers[key] for key in TRIGGER_KEYS},
        "rerolls": rerolls,
        "picks": picks,
        "declared_picks": declared,
        "pick_rate": _ratio(picks, lists),
        "nights": night_count,
        "nights_with_pick": nights_with_pick,
        "night_pick_rate": _ratio(nights_with_pick, night_count),
        "rerolls_per_night": round(rerolls / night_count, 2) if night_count else None,
        "lists_per_pick": _mean(lists_to_pick),
        "first_list_picks": first_list,
        "first_list_pick_rate": _ratio(first_list, picks),
        "rank_counts": {str(rank): ranks[rank] for rank in sorted(ranks)},
        "top1_share": _ratio(ranks[1], picks),
        "reasons": dict(sorted(reasons.items())),
        "avg_voters": _mean(voters),
        "silent_votes": silent,
        "ties": ties,
        "picked_then_played": followed,
        "top_picks": [
            {"appid": appid, "name": names.get(appid, ""), "picks": count}
            for appid, count in sorted(picked_games.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_PICKS]
        ],
    }
