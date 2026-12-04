"""Recommendation core: one set of filters and one ranking for every entry point.

The snapshot query, the live-curator fallback, the avoid list and the Demo radar
used to carry their own copies of the filter rules (SQL in one place, Python in
two others) and had drifted apart. This module is the single source of truth.
It works on plain game dicts as decoded from the snapshot, so it needs no
database and is easy to test.

Ranking is a *fit* score — how well a game suits tonight's group of friends —
rather than the raw Steam tier. The 9-tier grouping the replies are built around
is kept: the tier decides the section, the fit score decides which games fill it.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Any, Iterable

from .constants import (
    COOP_CORE_TAGS,
    FEED_NAME_PREFIX,
    LONG_SESSION_TAGS,
    PVP_TAGS,
    QUIRKY_TAG_NAMES,
    SHORT_SESSION_TAGS,
    TAG_ALIASES,
)

SESSION_CHOICES = ("short", "medium", "long")
SESSION_ZH = {"short": "短局", "medium": "一两小时", "long": "不限时"}

# Steam only shows a tier label once a game has this many reviews, so a tier is
# evidence of volume even when a row lacks total_reviews.
_TIER_MIN_REVIEWS = {9: 500, 8: 50, 7: 10, 6: 10, 5: 10, 4: 10, 3: 10, 2: 50, 1: 500}
# Typical positive rate inside each tier, used when a row has a tier but no percentage.
_TIER_TYPICAL_RATE = {9: 0.97, 8: 0.88, 7: 0.85, 6: 0.75, 5: 0.55, 4: 0.30, 3: 0.20, 2: 0.15, 1: 0.10}
_PRIOR_RATE = 0.70  # what we assume about a game nobody has reviewed yet
_PRIOR_WEIGHT = 25.0  # how many reviews that assumption is worth

# Fit-score weights, in points. Quality dominates so a weak game never wins on
# vibes alone; inside a quality band the friends-night signals decide.
W_QUALITY = 45.0
W_CURATOR = 4.0  # x log2(1 + human curators): 1 -> 4, 2 -> 6.3, 3 -> 8
W_FEED = 1.0  # per machine-feed hit (popular wishlist, physics/party charts)
FEED_CAP = 3
W_QUIRKY = 7.0  # the "friendslop" DNA this project is built around
W_COOP_CORE = 2.0  # co-op is one of the game's defining tags, not a side mode
W_PVP_ONLY = -6.0  # PvP-centric game with no co-op tag near the top
W_PLAYERS_FIT = 3.0
W_SESSION = 5.0
W_FREE = 2.0
W_CHEAP = 1.0
# Steam Remote Play Together: the host owns the game and friends stream in for free.
# Worth more when the group asked for a tight budget, yet a cheap one-copy game only
# ties a free game (W_CHEAP + W_ONE_COPY_TIGHT == W_FREE), never beats it.
W_ONE_COPY = 0.5
W_ONE_COPY_TIGHT = 1.0
W_FRESH = 2.0
FRESH_DAYS = 90


@dataclass(frozen=True)
class Criteria:
    """What the group asked for. ``any`` (or None) means no constraint."""

    horror: str = "any"
    budget: str = "any"
    players: int | None = None
    mode: str = "online"
    tag: str | None = None
    session: str | None = None

    @classmethod
    def build(cls, *, horror=None, budget=None, players=None, mode=None, tag=None, session=None) -> "Criteria":
        try:
            n_players = int(players) if players not in (None, "", 0) else None
        except (TypeError, ValueError):
            n_players = None
        return cls(
            horror=horror or "any",
            budget=budget or "any",
            players=n_players,
            mode=mode or "online",
            tag=(str(tag).strip() or None) if tag else None,
            session=normalize_session(session),
        )


# --------------------------------------------------------------------------- helpers


def as_list(value: Any) -> list:
    """Decode a JSON-array column (or pass a list through)."""
    if value is None or value == "":
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return [value]
        return parsed if isinstance(parsed, list) else [parsed]
    return [value]


def tags_of(game: dict) -> list[str]:
    raw = game.get("tags_json") if "tags_json" in game else game.get("tags")
    return [str(t) for t in as_list(raw) if str(t).strip()]


def _curator_names(game: dict) -> list[str]:
    raw = game.get("curators_json") if "curators_json" in game else game.get("curators")
    return [str(n) for n in as_list(raw) if str(n).strip()]


def human_curators(game: dict) -> list[str]:
    """Named human Steam curators backing the game (machine feeds excluded)."""
    return [n for n in _curator_names(game) if not n.startswith(FEED_NAME_PREFIX)]


def feed_hits(game: dict) -> list[str]:
    """Machine discovery feeds the game showed up in (wishlist / physics / party charts)."""
    raw = game.get("feeds_json") if "feeds_json" in game else game.get("feeds")
    feeds = [str(n) for n in as_list(raw) if str(n).strip()]
    legacy = [n for n in _curator_names(game) if n.startswith(FEED_NAME_PREFIX)]
    return list(dict.fromkeys(feeds + legacy))


def human_curator_count(game: dict) -> int:
    names = _curator_names(game)
    if names:
        return len(human_curators(game))
    # Rows built by hand (tests, the live fallback) may carry only a count.
    return int(game.get("curator_count") or 0)


def _has_any(tags: Iterable[str], vocab: set[str]) -> bool:
    return any(t in vocab for t in tags)


def _price(game: dict) -> float | None:
    raw = game.get("price_cny")
    if raw in (None, ""):
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def one_copy_for_all(game: dict) -> bool:
    """A paid game with Steam Remote Play Together: one copy on the host's account covers the whole group."""
    if not game.get("remote_play") or game.get("is_free"):
        return False
    price = _price(game)
    return price is not None and price > 0


def normalize_session(value: Any) -> str | None:
    """Map 'short' / '短局（30-60分钟）' / '一两个小时' / '不限时' … onto short|medium|long."""
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    if text in SESSION_CHOICES:
        return text
    if re.search(r"不限|通宵|整晚|一晚上|长线|长期|long|unlimited", text):
        return "long"
    if re.search(r"短|半小时|30\s*分|quick|short", text):
        return "short"
    if re.search(r"一两个?小时|两个?小时|1\s*[-~～到至]\s*2|medium", text):
        return "medium"
    return None


# --------------------------------------------------------------------------- filters


def is_playable(game: dict) -> bool:
    """True only if the game can be downloaded and played tonight (released, free, or has a Demo)."""
    is_free = bool(game.get("is_free"))
    has_demo = bool(game.get("has_demo")) or str(game.get("type", "")).lower() == "demo"
    if is_free or has_demo:
        return True
    if game.get("coming_soon"):
        return False
    price = _price(game)
    has_price = price is not None and price > 0
    has_reviews = int(game.get("review_score") or 0) > 0 or int(game.get("total_reviews") or 0) > 0
    return has_price or has_reviews


def horror_ok(game: dict, horror: str | None) -> bool:
    if horror in (None, "", "any"):
        return True
    level = game.get("horror_level") or "none"
    if horror == "mild":
        # Funny horror (R.E.P.O.-style screaming-and-laughing) counts as mild.
        funny = any("欢乐" in t or "喜剧" in t for t in tags_of(game))
        return level == "mild" or (level == "scary" and funny)
    return level == horror


def budget_ok(game: dict, budget: str | None) -> bool:
    if budget in (None, "", "any"):
        return True
    is_free = bool(game.get("is_free"))
    has_demo = bool(game.get("has_demo"))
    price = _price(game)
    if budget == "free_or_demo":
        return is_free or has_demo
    if budget == "under_50":
        return is_free or (price is not None and 0 < price < 50) or (has_demo and (price is None or price <= 0))
    if budget == "any_paid":
        return not is_free
    return True


def players_ok(game: dict, players: int | None) -> bool:
    if not players:
        return True
    cap = game.get("max_players")
    return cap in (None, "") or int(cap) >= int(players)


def mode_ok(game: dict, mode: str | None) -> bool:
    if mode == "online":
        return bool(game.get("online_coop"))
    if mode == "local":
        return bool(game.get("local_coop"))
    return True


def tag_ok(game: dict, tag: str | None) -> bool:
    """Match a preference tag ('独立', 'indie', '肉鸽', 'demo' …) against tags, categories, name and blurb."""
    if not tag:
        return True
    key = tag.strip().lower()
    targets = {t.lower() for t in TAG_ALIASES.get(key, [tag.strip()])}
    if key in {"demo", "试玩", "new_demo", "新品试玩"} and game.get("has_demo"):
        return True
    haystack = [t.lower() for t in tags_of(game)]
    haystack += [str(c).lower() for c in as_list(game.get("categories_json"))]
    haystack.append(str(game.get("name", "")).lower())
    haystack.append(str(game.get("short_desc", "") or "").lower())
    return any(t in item or item in t for t in targets for item in haystack if item)


def matches(game: dict, criteria: Criteria) -> bool:
    return (
        is_playable(game)
        and horror_ok(game, criteria.horror)
        and budget_ok(game, criteria.budget)
        and players_ok(game, criteria.players)
        and mode_ok(game, criteria.mode)
        and tag_ok(game, criteria.tag)
    )


def linked_ids(game: dict) -> set[int]:
    """The game's own appid plus its Demo / full-game counterpart."""
    ids = {int(game.get("appid") or 0)}
    for key in ("demo_appid", "fullgame_appid"):
        if game.get(key):
            ids.add(int(game[key]))
    return ids


def drop_excluded(rows: Iterable[dict], excluded: set[int]) -> list[dict]:
    """Remove games the group already played or rejected — including the other half of a Demo/full-game pair."""
    if not excluded:
        return list(rows)
    return [r for r in rows if not (linked_ids(r) & excluded)]


def dedupe_pairs(rows: Iterable[dict]) -> list[dict]:
    """Keep only the first (best-ranked) entry of each Demo + full-game pair."""
    seen: set[int] = set()
    out: list[dict] = []
    for row in rows:
        ids = linked_ids(row)
        if ids & seen:
            continue
        seen.update(ids)
        out.append(row)
    return out


# --------------------------------------------------------------------------- ranking


def quality(game: dict) -> float:
    """Positive rate shrunk toward a prior by review volume (0..1): 100% from 3 reviews is not 'great' yet."""
    tier = int(game.get("review_score") or 0)
    n = int(game.get("total_reviews") or 0)
    pct = game.get("positive_pct")
    rate = float(pct) / 100.0 if pct not in (None, "") else 0.0
    if rate <= 0 and n == 0:
        if tier not in _TIER_TYPICAL_RATE:
            return _PRIOR_RATE
        rate = _TIER_TYPICAL_RATE[tier]
    n_eff = max(n, _TIER_MIN_REVIEWS.get(tier, 0))
    return (rate * n_eff + _PRIOR_RATE * _PRIOR_WEIGHT) / (n_eff + _PRIOR_WEIGHT)


def fit(game: dict, criteria: Criteria) -> tuple[float, list[str]]:
    """Score how well a game suits tonight's group, with short human-readable reasons."""
    tags = tags_of(game)
    top6, top8, top10 = tags[:6], tags[:8], tags[:10]
    reasons: list[str] = []
    points = W_QUALITY * quality(game)

    n_cur = human_curator_count(game)
    if n_cur:
        points += W_CURATOR * math.log2(1 + n_cur)
        reasons.append(f"{n_cur}位鉴赏家推荐")
    points += W_FEED * min(len(feed_hits(game)), FEED_CAP)

    if _has_any(top10, QUIRKY_TAG_NAMES):
        points += W_QUIRKY
        reasons.append("欢乐整活向")
    if _has_any(top6, COOP_CORE_TAGS):
        points += W_COOP_CORE
    if _has_any(top8, PVP_TAGS) and not _has_any(top8, COOP_CORE_TAGS):
        points += W_PVP_ONLY

    cap = game.get("max_players")
    if criteria.players and cap not in (None, "") and int(cap) >= criteria.players:
        points += W_PLAYERS_FIT
        reasons.append(f"支持{int(cap)}人")

    if criteria.session == "short":
        short_hit, long_hit = _has_any(top10, SHORT_SESSION_TAGS), _has_any(top6, LONG_SESSION_TAGS)
        if short_hit and not long_hit:
            points += W_SESSION
            reasons.append("短局友好")
        elif long_hit and not short_hit:
            points -= W_SESSION
    elif criteria.session == "long" and _has_any(top10, LONG_SESSION_TAGS):
        points += W_SESSION
        reasons.append("适合长线开荒")

    price = _price(game)
    if str(game.get("type", "")).lower() == "demo" or (game.get("has_demo") and not game.get("is_free")):
        points += W_FREE
        reasons.append("免费试玩Demo")
    elif game.get("is_free"):
        points += W_FREE
        reasons.append("免费")
    else:
        if price is not None and 0 < price < 50:
            points += W_CHEAP
        if one_copy_for_all(game):
            points += W_ONE_COPY_TIGHT if criteria.budget == "under_50" else W_ONE_COPY
            reasons.append("一人买全员玩")

    age = game.get("release_age_days")
    if age not in (None, "") and 0 <= int(age) <= FRESH_DAYS:
        points += W_FRESH
        reasons.append("近期新作")
    return round(points, 2), reasons


def rank(games: Iterable[dict], criteria: Criteria) -> list[dict]:
    """Return copies of ``games`` sorted best-fit first, each carrying ``fit_score`` and ``fit_reasons``."""
    scored = []
    for g in games:
        score, reasons = fit(g, criteria)
        scored.append(dict(g, fit_score=score, fit_reasons=reasons))
    scored.sort(
        key=lambda g: (
            -g["fit_score"],
            -int(g.get("review_score") or 0),
            -float(g.get("positive_pct") or 0.0),
            int(g.get("appid") or 0),
        )
    )
    return scored


def group_by_tier(ranked: Iterable[dict], limit_per_tier: int) -> dict[str, list[dict]]:
    """Bucket ranked games into Steam review tiers (9 -> 0), keeping fit order inside each tier."""
    buckets: dict[int, list[dict]] = {}
    for g in ranked:
        buckets.setdefault(int(g.get("review_score") or 0), []).append(g)
    cap = max(1, int(limit_per_tier))
    return {str(tier): rows[:cap] for tier, rows in sorted(buckets.items(), reverse=True)}


def pick_display(groups: dict, max_total: int = 6) -> list[tuple[int, dict]]:
    """The (tier, game) pairs a reply shows, in order: best tiers first, two per tier when three or more tiers exist."""
    selected: list[tuple[int, dict]] = []
    tier_items = list(groups.items())
    per_tier = 2 if len(tier_items) >= 3 else 3
    for tier, games in tier_items:
        if len(selected) >= max_total:
            break
        for g in games[: min(per_tier, max_total - len(selected))]:
            selected.append((int(tier), g))
    return selected
