"""FastMCP server for the co-op game picker (cloud snapshot + live curator fallback).

The tool functions are plain Python too: the KOOK bot calls them directly.
Filtering and ranking live in engine.py and KMarkdown output in render.py, so
the MCP tools and the bot always agree.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Literal, Optional

from . import db, engine, extractor, render, state_store, stats
from .constants import CURATOR_SOURCES, REVIEW_TIERS
from .steam_client import SteamClient

try:
    from mcp.server.fastmcp import FastMCP
except ImportError as exc:  # pragma: no cover - exercised in minimal installs
    FastMCP = None
    _MCP_IMPORT_ERROR = exc
else:
    _MCP_IMPORT_ERROR = None

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = ROOT / "data" / "games.sqlite"
DB_PATH = Path(os.getenv("COOP_NIGHT_PICKER_DB", str(DEFAULT_DB_PATH)))
USER_LOG_PATH = Path(os.getenv("COOP_NIGHT_PICKER_USER_LOG", str(ROOT / "data" / "user_log.json")))
CLOUD_DB_URL = os.getenv(
    "COOP_NIGHT_PICKER_CLOUD_DB_URL",
    "https://raw.githubusercontent.com/Wattson-Law/What-To-play-Tonight/main/data/games.sqlite",
)
CLOUD_CACHE_PATH = Path(tempfile.gettempdir()) / "coop-night-picker-cloud-games.sqlite"
_CLOUD_ETAG: str | None = None
_LAST_CLOUD_CHECK_AT: float = 0.0
# The KOOK bot writes the play log from worker threads (replies) and from vote timers;
# every read-modify-write of the log file holds this lock so no update is lost.
_LOG_LOCK = threading.RLock()

if FastMCP is not None:
    mcp = FastMCP("今晚玩什么 (coop-night-picker)")
else:
    mcp = None

# Kept for callers that imported the old private helpers.
_HORROR_ZH, _BUDGET_ZH, _MODE_ZH = render.HORROR_ZH, render.BUDGET_ZH, render.MODE_ZH
_fmt_title = render.fmt_title
_compact_url = render.compact_url
_truncate = render.truncate
_markdown = render.recommendation_markdown
_demo_radar_markdown = render.demo_radar_markdown
_dedupe_demo_pairs = engine.dedupe_pairs
_select_display_items = engine.pick_display


# --------------------------------------------------------------------------- play log


def _load_log(path: Path | None = None) -> dict:
    path = Path(path) if path is not None else USER_LOG_PATH
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return state_store.normalize_state(value)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return state_store.normalize_state({})


def _records(log: dict, scope: str = "default") -> list[dict]:
    norm = state_store.normalize_state(log)
    bucket = norm.get("scopes", {}).get(scope or "default") or {}
    records = bucket.get("records", [])
    if isinstance(records, list):
        return [r for r in records if isinstance(r, dict)]
    return []


def _excluded(log: dict, scope: str = "default") -> set[int]:
    # Only played/avoided exclude; wishlist and picked (won a group vote) stay recommendable.
    return {
        int(r["appid"])
        for r in _records(log, scope=scope)
        if r.get("status") in state_store.EXCLUDING_STATUSES and str(r.get("appid", "")).isdigit()
    }


def _save_log(log: dict, path: Path | None = None, *, sync_cloud: bool = True) -> None:
    path = Path(path) if path is not None else USER_LOG_PATH
    norm = state_store.normalize_state(log)
    # Mirror default scope into top-level "records" for legacy readers/tests
    default_recs = (norm.get("scopes", {}).get("default") or {}).get("records", [])
    disk_payload = {
        "version": 2,
        "records": default_recs,
        "scopes": norm["scopes"],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".user_log.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(disk_payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)
    if sync_cloud and path == USER_LOG_PATH:
        store = state_store.get_default_cloud_store()
        if store is not None:
            try:
                ok = store.push(norm)
            except Exception as exc:  # never let cloud sync break a reply
                ok = False
                store.last_error = f"{type(exc).__name__}: {exc}"
            if not ok:
                # Visible in the Actions log, so a broken bot-state sync no longer fails silently.
                print(f"Cloud play-log sync failed: {getattr(store, 'last_error', '') or 'unknown error'}", flush=True)


def sync_cloud_user_log() -> bool:
    """Pull cloud-persisted play/dislike logs from GitHub bot-state branch and merge with local."""
    store = state_store.get_default_cloud_store()
    if store is None:
        return False
    remote = store.pull()
    if remote is None:
        return False
    with _LOG_LOCK:
        local = _load_log()
        merged = state_store.merge_state_payloads(remote, local)
        _save_log(merged, sync_cloud=False)
    return True


# --------------------------------------------------------------------------- snapshot access


def _download_cloud_snapshot(target_path: Path | None = None, *, use_etag: bool = False) -> bool:
    global _CLOUD_ETAG
    if not CLOUD_DB_URL or os.getenv("COOP_NIGHT_PICKER_DISABLE_CLOUD") == "1":
        return False
    dest = Path(target_path) if target_path is not None else CLOUD_CACHE_PATH
    headers = {"User-Agent": "Mozilla/5.0"}
    if use_etag and _CLOUD_ETAG and dest.exists():
        headers["If-None-Match"] = _CLOUD_ETAG
    try:
        req = urllib.request.Request(CLOUD_DB_URL, headers=headers)
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = resp.read()
            if resp.status == 200 and data.startswith(b"SQLite format 3"):
                dest.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp_name = tempfile.mkstemp(prefix=".cloud-games.", suffix=".tmp", dir=dest.parent)
                try:
                    with os.fdopen(fd, "wb") as fh:
                        fh.write(data)
                        fh.flush()
                        os.fsync(fh.fileno())
                    os.replace(tmp_name, dest)
                finally:
                    if os.path.exists(tmp_name):
                        os.unlink(tmp_name)
                etag = resp.headers.get("ETag") if hasattr(resp, "headers") and resp.headers else None
                if etag:
                    _CLOUD_ETAG = etag
                return True
    except urllib.error.HTTPError:
        return False  # 304 Not Modified lands here too
    except Exception:
        return False
    return False


def refresh_cloud_snapshot(*, min_interval_sec: float = 1800.0, force: bool = False) -> bool:
    """Check GitHub raw snapshot via ETag and hot-swap CLOUD_CACHE_PATH when a newer build lands."""
    global _LAST_CLOUD_CHECK_AT
    if DB_PATH != DEFAULT_DB_PATH or os.getenv("COOP_NIGHT_PICKER_DISABLE_CLOUD") == "1":
        return False
    now = time.time()
    if not force and now - _LAST_CLOUD_CHECK_AT < min_interval_sec:
        return False
    _LAST_CLOUD_CHECK_AT = now
    return _download_cloud_snapshot(CLOUD_CACHE_PATH, use_etag=True)


def _open_snapshot():
    if DB_PATH.exists():
        # Prefer a fresher hot-reloaded cloud cache when running against the default checkout DB
        if (
            DB_PATH == DEFAULT_DB_PATH
            and os.getenv("COOP_NIGHT_PICKER_DISABLE_CLOUD") != "1"
            and CLOUD_CACHE_PATH.exists()
            and CLOUD_CACHE_PATH.stat().st_mtime > DB_PATH.stat().st_mtime
        ):
            try:
                return db.init_db(CLOUD_CACHE_PATH)
            except Exception:
                pass
        try:
            return db.init_db(DB_PATH)
        except Exception:
            return None
    if DB_PATH == DEFAULT_DB_PATH and _download_cloud_snapshot(CLOUD_CACHE_PATH) and CLOUD_CACHE_PATH.exists():
        try:
            return db.init_db(CLOUD_CACHE_PATH)
        except Exception:
            return None
    return None


def _snapshot_info(conn) -> dict:
    meta = db.get_snapshot_meta(conn)
    return {k: meta[k] for k in ("built_at", "review_source", "player_quotes", "games") if k in meta}


# --------------------------------------------------------------------------- shaping results


def _question_list(horror, budget, players, session_duration=None):
    questions = []
    if horror is None:
        questions.append(
            {
                "param": "horror",
                "question": "恐怖游戏能接受吗？",
                "options": ["一点都不行 (none)", "微恐/心理恐怖可以 (mild)", "越吓人越好 (scary)", "都行 (any)"],
            }
        )
    if budget is None:
        questions.append(
            {
                "param": "budget",
                "question": "想白嫖免费游戏/试玩 Demo，还是愿意花钱买？",
                "options": ["只看免费或有免费Demo的 (free_or_demo)", "50元以内便宜好玩的 (under_50)", "价格无所谓，好玩就行 (any)"],
            }
        )
    if players is None:
        questions.append({"param": "players", "question": "今晚大概几个人一起玩？（比如 2 人、4 人）", "options": ["2人", "3-4人", "5人以上"]})
    if session_duration is None:
        questions.append(
            {
                "param": "session_duration",
                "question": "今晚准备玩多久？",
                "options": ["短局（30-60分钟）(short)", "一两个小时 (medium)", "不限时/通宵 (long)"],
            }
        )
    return questions


def _quote_rank(quote: dict, positive: bool) -> tuple[int, int]:
    """Prefer player sentences about the co-op experience (or, for avoid evidence, about network/dealbreakers),
    then curator blurbs, then other player sentences; ties broken by helpful votes."""
    dims = set(engine.as_list(quote.get("dimensions_json")))
    curator = render.is_curator_quote(quote)
    wanted = {"coop_quality"} if positive else {"network", "dealbreaker"}
    tier = 3 if (not curator and dims & wanted) else (2 if curator else 1)
    return tier, int(quote.get("votes_helpful") or 0)


def _pick_quotes(rows: list[dict], *, positive: bool, limit: int) -> list[dict]:
    pool = [q for q in rows if bool(q.get("voted_up")) == positive and str(q.get("quote_text") or "").strip()]
    pool.sort(key=lambda q: _quote_rank(q, positive), reverse=True)
    return pool[: max(0, limit)]


def _format_game(game, conn=None):
    score = int(game.get("review_score") or 0)
    tier = REVIEW_TIERS.get(score, REVIEW_TIERS[0])
    formatted = {
        "appid": int(game["appid"]),
        "name": game.get("name", ""),
        "type": game.get("type", "game"),
        "review_score": score,
        "review_tier": tier["zh"],
        "stars": tier["stars"],
        "positive_pct": game.get("positive_pct", 0),
        "schinese_pct": game.get("schinese_pct"),
        "total_reviews": game.get("total_reviews", 0),
        "price_cny": game.get("price_cny", 0),
        "is_free": bool(game.get("is_free")),
        "has_demo": bool(game.get("has_demo")),
        "horror_level": game.get("horror_level", "none"),
        "max_players": game.get("max_players"),
        "online_coop": bool(game.get("online_coop", True)),
        "local_coop": bool(game.get("local_coop")),
        "remote_play": bool(game.get("remote_play")),
        "short_desc": game.get("short_desc") or "",
        "short_desc_zh": game.get("short_desc_zh") or "",
        "tags": engine.tags_of(game),
        "curator_count": engine.human_curator_count(game),
        "curators": engine.human_curators(game),
        "feeds": engine.feed_hits(game),
        "fit_score": game.get("fit_score"),
        "fit_reasons": list(game.get("fit_reasons") or []),
        "avoid_reasons": engine.as_list(game.get("avoid_reasons_json") or game.get("avoid_reasons")),
        "release_date": game.get("release_date") or "",
        "release_age_days": game.get("release_age_days"),
        "current_players": int(game.get("current_players") or 0),
        "followers": int(game.get("followers") or 0),
        "delta_ccu": int(game.get("delta_ccu") or 0),
        "delta_followers": int(game.get("delta_followers") or 0),
        "recent_news_count": int(game.get("recent_news_count") or 0),
        "has_schinese": bool(game.get("has_schinese")),
        "has_trailer": bool(game.get("has_trailer")),
        "has_ai_disclosure": bool(game.get("has_ai_disclosure")),
        "potential_score": float(game.get("potential_score") or 0.0),
        "is_demo_radar": bool(game.get("is_demo_radar")),
        "demo_appid": game.get("demo_appid"),
        "fullgame_appid": game.get("fullgame_appid"),
    }
    if conn is not None:
        try:
            rows = db.get_quotes(conn, int(game["appid"]))
        except Exception:
            rows = []
        formatted["quotes"] = _pick_quotes(rows, positive=True, limit=2)
        formatted["negative_quotes"] = _pick_quotes(rows, positive=False, limit=1)
    else:
        formatted["quotes"] = game.get("quotes", [])
        formatted["negative_quotes"] = game.get("negative_quotes", [])
    return formatted


def _recommendation_payload(groups, avoid, criteria, *, horror, budget, players, mode, tag, session_duration, source, extra_meta, snapshot):
    displayed = [g for _, g in engine.pick_display(groups)]
    return {
        "status": "ok",
        "groups": groups,
        "recommended": displayed,
        "avoid_list": avoid,
        "query": {
            "horror": horror,
            "budget": budget,
            "players": players,
            "mode": mode,
            "session_duration": session_duration,
            "tag": tag,
        },
        "meta": {
            "source": source,
            "count": sum(map(len, groups.values())),
            "session_duration": criteria.session,
            "session_duration_applied": criteria.session is not None,
            "ranking": "tonight_fit",
            "snapshot": snapshot,
            **extra_meta,
        },
        "markdown_preview": render.recommendation_markdown(
            groups,
            avoid,
            players,
            horror,
            budget,
            mode,
            tag=tag,
            session=criteria.session,
            snapshot_built_at=snapshot.get("built_at"),
        ),
    }


def _live_curator_recommend(criteria, excluded, limit_per_tier, *, horror, budget, players, mode, tag, session_duration):
    """No snapshot reachable: ask a few curators directly. Coarser data, same filters and ranking."""
    client = SteamClient()
    by_app: dict[int, dict] = {}
    for curator in CURATOR_SOURCES[:4]:
        raw = client.curator_recommendations(curator["clanid"], tagids="3843", start=0, count=25)
        if isinstance(raw, dict) and raw.get("unavailable"):
            continue
        for item in extractor.parse_curator_recommendations(raw, curator_name=curator["name"], clanid=curator["clanid"]):
            aid = int(item["appid"])
            tag_ids = set(item.get("tag_ids", []))
            rec = by_app.setdefault(
                aid,
                {
                    "appid": aid,
                    "name": item["name"],
                    "type": "demo" if item.get("has_demo") else "game",
                    "review_score": 8 if item.get("voted_up") else 3,
                    "positive_pct": 90.0 if item.get("voted_up") else 35.0,
                    "schinese_pct": None,
                    "total_reviews": 0,
                    "price_cny": item.get("price_cny", 0.0),
                    "is_free": item.get("is_free", 0),
                    "has_demo": item.get("has_demo", 0),
                    "horror_level": "scary" if {1667, 3978} & tag_ids else ("mild" if 1721 in tag_ids else "none"),
                    "max_players": item.get("max_players"),
                    "online_coop": 1,
                    "local_coop": int(3841 in tag_ids or 7368 in tag_ids),
                    "tags_json": item.get("tags_json", []),
                    "curators_json": [],
                    "curator_count": 0,
                    "quotes": [],
                    "negative_quotes": [],
                    "avoid_reasons_json": [],
                    "is_avoid": 0,
                },
            )
            quote_obj = {
                "quote_text": item["quote_text"],
                "votes_helpful": 999 if item.get("voted_up") else 500,
                "review_url": item["review_url"],
                "voted_up": item.get("voted_up", 1),
            }
            if item.get("voted_up"):
                if curator["name"] not in rec["curators_json"]:
                    rec["curators_json"].append(curator["name"])
                    rec["curator_count"] += 1
                rec["quotes"].append(quote_obj)
            else:
                rec["is_avoid"] = 1
                rec["avoid_reasons_json"].append(f"鉴赏家避雷({curator['name']})")
                rec["negative_quotes"].append(quote_obj)

    if not by_app:
        return None
    pool = engine.drop_excluded([g for g in by_app.values() if engine.matches(g, criteria)], excluded)
    ranked = engine.rank([g for g in pool if not g.get("is_avoid")], criteria)
    groups = {
        tier: [_format_game(g, None) for g in games]
        for tier, games in engine.group_by_tier(ranked, limit_per_tier).items()
    }
    avoid = [_format_game(g, None) for g in engine.rank([g for g in pool if g.get("is_avoid")], criteria)[:3]]
    return _recommendation_payload(
        groups,
        avoid,
        criteria,
        horror=horror,
        budget=budget,
        players=players,
        mode=mode,
        tag=tag,
        session_duration=session_duration,
        source="live_curators",
        extra_meta={"excluded_appids": sorted(excluded)},
        snapshot={},
    )


# --------------------------------------------------------------------------- tools


def recommend_coop_games(
    horror: Optional[Literal["none", "mild", "scary", "any"]] = None,
    budget: Optional[Literal["free_or_demo", "under_50", "any_paid", "any"]] = None,
    players: Optional[int] = None,
    mode: Literal["online", "local", "any"] = "online",
    confirmed: bool = False,
    limit_per_tier: int = 3,
    session_duration: Optional[str] = None,
    tag: Optional[str] = None,
    scope: str = "default",
    extra_excluded: Optional[list[int]] = None,
) -> dict:
    """推荐今晚和朋友开黑的 Steam 联机游戏：按 Steam 九档评价分组，附鉴赏家/玩家原话理由和避雷榜。

    调用规则：
    1. 用户没说清人数、恐怖接受度、预算、时长时，先用已知参数调用（confirmed=False），
       工具返回 status=need_more_info 和问题列表；请在【一轮回复】内把问题问完，不要自己猜。
    2. 拿到回答后带上参数并设置 confirmed=True 再调用一次，返回分组榜单。
    3. 直接把 markdown_preview 展示给用户即可；recommended 是展示顺序（"第2个"即 recommended[1]）。

    参数：
    - horror: none 不恐怖 / mild 微恐（含搞笑向恐怖）/ scary 越吓人越好 / any 都行
    - budget: free_or_demo 只看免费或有免费 Demo / under_50 50元以内 / any_paid 只看付费 / any 不限
    - players: 今晚人数，过滤掉人数上限不够的游戏
    - mode: online 在线合作 / local 本地同屏 / any
    - session_duration: short（短局 30-60 分钟）/ medium（一两个小时）/ long（不限时、通宵），影响排序
    - tag: 偏好类型，如 独立 / demo / 生存 / 解谜 / 肉鸽 / 沙盒 / 射击 / 欢乐
    - scope: 记录分组（同一群/同一人共享"玩过/避雷"名单），默认 default
    """
    questions = _question_list(horror, budget, players, session_duration)
    if not confirmed and questions:
        return {
            "status": "need_more_info",
            "instruction_for_assistant": "请在一轮回复内问完这些问题；收到答案后传入具体参数并设置 confirmed=True。",
            "questions": questions,
        }
    if horror is None or budget is None or players is None:
        return {
            "status": "need_more_info",
            "instruction_for_assistant": "请补齐筛选参数并设置 confirmed=True。",
            "questions": _question_list(horror, budget, players, session_duration),
        }
    criteria = engine.Criteria.build(
        horror=horror, budget=budget, players=players, mode=mode, tag=tag, session=session_duration
    )
    excluded = _excluded(_load_log(), scope=scope)
    if extra_excluded:
        excluded |= {int(x) for x in extra_excluded if str(x).isdigit()}
    shape = dict(horror=horror, budget=budget, players=players, mode=mode, tag=tag, session_duration=session_duration)

    conn = _open_snapshot()
    if conn is None:
        if DB_PATH == DEFAULT_DB_PATH:
            live = _live_curator_recommend(criteria, excluded, limit_per_tier, **shape)
            if live is not None:
                return live
        return {
            "status": "empty_snapshot",
            "message": "本地游戏快照不存在或无法读取，请等待 GitHub Actions 生成 data/games.sqlite。",
            "groups": {},
            "avoid_list": [],
            "markdown_preview": "",
        }
    try:
        if conn.execute("SELECT COUNT(*) FROM games").fetchone()[0] == 0:
            return {
                "status": "empty_snapshot",
                "message": "本地游戏快照为空，请先生成数据。",
                "groups": {},
                "avoid_list": [],
                "markdown_preview": "",
            }
        pool = engine.drop_excluded([r for r in db.candidate_rows(conn) if engine.matches(r, criteria)], excluded)
        picks = engine.dedupe_pairs(engine.rank(pool, criteria))
        groups = {
            tier: [_format_game(g, conn) for g in games]
            for tier, games in engine.group_by_tier(picks, limit_per_tier).items()
        }
        shown_ids = {g["appid"] for games in groups.values() for g in games}
        # The avoid list warns about games the group might actually reach for: same filters, most tempting first.
        traps = engine.drop_excluded(
            [r for r in db.candidate_rows(conn, avoid=True) if engine.matches(r, criteria) and int(r["appid"]) not in shown_ids],
            excluded,
        )
        avoid = [_format_game(g, conn) for g in engine.dedupe_pairs(engine.rank(traps, criteria))[:3]]
        return _recommendation_payload(
            groups,
            avoid,
            criteria,
            source="snapshot",
            extra_meta={"scope": scope, "excluded_appids": sorted(excluded)},
            snapshot=_snapshot_info(conn),
            **shape,
        )
    finally:
        conn.close()


def get_game_card(appid: int, include_quotes: int = 3) -> dict:
    """单款游戏的证据卡：全语言/简中双轨好评率、鉴赏家背书、玩家正负评原话（附原文链接）与避雷原因。"""
    conn = _open_snapshot()
    if conn is None:
        return {"status": "empty_snapshot", "appid": appid, "message": "本地游戏快照不存在。"}
    try:
        game = db.get_game(conn, appid)
        if game is None:
            return {"status": "not_found", "appid": appid}
        card = _format_game(game, conn)
        rows = db.get_quotes(conn, int(appid))
        n = max(1, int(include_quotes))
        card["positive_quotes"] = _pick_quotes(rows, positive=True, limit=n)
        card["negative_quotes"] = _pick_quotes(rows, positive=False, limit=n)
        card["quotes"] = card["positive_quotes"] + card["negative_quotes"]
        card["snapshot"] = _snapshot_info(conn)
        card["status"] = "ok"
        return card
    finally:
        conn.close()


def resolve_game(query: str, limit: int = 5) -> dict:
    """把模糊游戏名解析成 AppID：先查本地快照，不够再实时搜 Steam 商店。"""
    conn = _open_snapshot()
    local = []
    if conn is not None:
        try:
            local = db.search_games(conn, query, limit)
        finally:
            conn.close()
    result = {"status": "ok", "query": query, "items": local[:limit], "meta": {"source": "local", "network": None}}
    if len(local) >= limit:
        return result
    try:
        remote = SteamClient().store_search(query, l="schinese", cc="cn")
        if isinstance(remote, dict) and remote.get("unavailable"):
            result["meta"]["network"] = {
                "ok": False,
                "error": remote.get("error", "Steam search unavailable"),
                "status_code": remote.get("status_code"),
            }
            return result
        if isinstance(remote, str):
            items = extractor.parse_search_html(remote)
        elif isinstance(remote, dict):
            items = remote.get("items") or extractor.parse_search_html(
                remote.get("results_html") or remote.get("html") or remote.get("text") or ""
            )
        elif isinstance(remote, list):
            items = remote
        else:
            items = []
        seen_ids = {int(x["appid"]) for x in result["items"] if x.get("appid") is not None}
        for item in items:
            if len(result["items"]) >= limit:
                break
            aid = item.get("appid") if isinstance(item, dict) else None
            if aid is not None and int(aid) in seen_ids:
                continue
            if aid is not None:
                seen_ids.add(int(aid))
            result["items"].append(item)
        result["meta"]["source"] = "local+steam"
    except Exception as exc:
        result["meta"]["network"] = {"ok": False, "error": str(exc)}
    return result


def _lookup_game_name(appid: int) -> str:
    conn = _open_snapshot()
    if conn is None:
        return ""
    try:
        g = db.get_game(conn, int(appid))
        return str(g.get("name") or "").strip() if g else ""
    finally:
        conn.close()


def log_play(
    appid: int,
    status: Literal["played", "avoided", "wishlist"],
    note: str = "",
    scope: str = "default",
    name: str = "",
) -> dict:
    """记录玩过 / 踩雷 / 想玩。played 与 avoided 会从之后的推荐里排除（连同对应的 Demo/正式版）。"""
    if status not in {"played", "avoided", "wishlist"}:
        return {"status": "error", "message": "status 必须是 played、avoided 或 wishlist。"}
    aid = int(appid)
    scope_key = scope or "default"
    game_name = str(name or "").strip() or _lookup_game_name(aid)
    now_ts = time.time()
    with _LOG_LOCK:
        log = _load_log()
        bucket = log["scopes"].setdefault(scope_key, {"records": [], "deleted": {}})
        records = [r for r in bucket.get("records", []) if int(r.get("appid", 0)) != aid]
        records.append(
            {
                "appid": aid,
                "status": status,
                "name": game_name,
                "note": str(note or "").strip(),
                "updated_at": now_ts,
            }
        )
        bucket["records"] = records
        bucket.setdefault("deleted", {}).pop(str(aid), None)
        _save_log(log)
    return {
        "status": "saved",
        "appid": aid,
        "name": game_name,
        "scope": scope_key,
        "saved_status": status,
        "excluded": status in {"played", "avoided"},
        "excluded_appid": aid if status in {"played", "avoided"} else None,
    }


def unlog_play(appid: int, scope: str = "default") -> dict:
    """撤销一条玩过/避雷/想玩记录，该游戏会重新进入推荐。"""
    aid = int(appid)
    scope_key = scope or "default"
    with _LOG_LOCK:
        log = _load_log()
        bucket = log["scopes"].setdefault(scope_key, {"records": [], "deleted": {}})
        before = bucket.get("records", [])
        removed = [r for r in before if int(r.get("appid", 0)) == aid]
        if not removed:
            return {"status": "not_found", "appid": aid, "scope": scope_key}
        bucket["records"] = [r for r in before if int(r.get("appid", 0)) != aid]
        bucket.setdefault("deleted", {})[str(aid)] = time.time()
        _save_log(log)
    return {
        "status": "removed",
        "appid": aid,
        "name": removed[-1].get("name") or _lookup_game_name(aid),
        "scope": scope_key,
    }


def list_play_log(scope: str = "default") -> dict:
    """列出该分组的玩过/避雷/想玩记录（最新在前）。"""
    scope_key = scope or "default"
    log = _load_log()
    records = sorted(
        _records(log, scope=scope_key),
        key=lambda r: float(r.get("updated_at") or 0.0),
        reverse=True,
    )
    return {"status": "ok", "scope": scope_key, "records": records}


def record_vote_result(entry: dict, scope: str = "default", winner_name: str = "") -> dict:
    """Store a finished KOOK group vote (bot only, not an MCP tool).

    The vote goes to the scope's ``vote_log``; a winner becomes a ``picked`` record,
    which stays in later recommendations. See ``state_store.apply_vote_result``.
    """
    scope_key = scope or "default"
    with _LOG_LOCK:
        log = _load_log()
        outcome = state_store.apply_vote_result(log, scope_key, entry, winner_name=winner_name)
        if outcome.get("logged"):
            _save_log(log)
    return {"scope": scope_key, **outcome}


def record_pick(appid: int, scope: str = "default", name: str = "") -> dict:
    """Store a game a KOOK group said it settled on when no vote card covers it (bot only, not an MCP tool).

    See ``state_store.apply_pick``; picks with a card go through ``record_vote_result``.
    """
    scope_key = scope or "default"
    aid = int(appid)
    with _LOG_LOCK:
        log = _load_log()
        outcome = state_store.apply_pick(log, scope_key, aid, name=str(name or "").strip() or _lookup_game_name(aid))
        if outcome.get("picked") is not None:
            _save_log(log)
    return {"scope": scope_key, **outcome}


def recommendation_stats(scope: str = "default", days: int = 30) -> dict:
    """推荐质量统计（来自 KOOK 群投票记录）：选中率、换一批次数、看几批才选中、胜出名次分布。

    days=0 统计全部保留的记录；scope="*" 汇总所有分组。
    """
    window = max(0, int(days or 0)) or None
    buckets = _load_log().get("scopes") or {}
    if scope == "*":
        chosen = buckets
    else:
        scope = scope or "default"
        chosen = {scope: buckets.get(scope) or {}}
    result = stats.compute(
        {key: bucket.get("vote_log") or [] for key, bucket in chosen.items()},
        {key: bucket.get("records") or [] for key, bucket in chosen.items()},
        days=window,
    )
    title = "全部分组推荐统计" if scope == "*" else "本群推荐统计"
    return {"status": "ok", "scope": scope, **result, "markdown": render.stats_markdown(result, title=title)}


def discover_potential_demos(
    max_age_days: int = 14,
    horror: Literal["none", "mild", "scary", "any"] = "any",
    players: Optional[int] = None,
    mode: Literal["online", "local", "any"] = "online",
    tag: Optional[str] = None,
    min_score: float = 8.0,
    limit: int = 6,
    scope: str = "default",
    extra_excluded: Optional[list[int]] = None,
) -> dict:
    """发现刚上线（1–14天）或处于试玩阶段的高潜力小而美 Demo，按实时在线/本体关注/日增速综合排序。"""
    excluded = _excluded(_load_log(), scope=scope)
    if extra_excluded:
        excluded |= {int(x) for x in extra_excluded if str(x).isdigit()}
    conn = _open_snapshot()
    if conn is None:
        return {
            "status": "empty_snapshot",
            "message": "本地游戏快照不存在或无法读取，请等待 GitHub Actions 生成 data/games.sqlite。",
            "items": [],
            "markdown_preview": "",
        }
    try:
        def radar(age_cap, floor):
            rows = db.recommend_potential_demos(
                conn,
                max_age_days=age_cap,
                horror=horror,
                players=players,
                mode=mode,
                tag=tag,
                min_score=floor,
                limit=max(limit * 3, 24),
            )
            return engine.dedupe_pairs(engine.drop_excluded(rows, excluded))

        widened = False
        rows = radar(max_age_days, min_score)
        if not rows:
            widened = True
            rows = radar(None, 0.0)
        items = [_format_game(r, conn) for r in rows[: max(1, int(limit))]]
        snapshot = _snapshot_info(conn)
        return {
            "status": "ok",
            "items": items,
            "query": {
                "max_age_days": max_age_days,
                "horror": horror,
                "players": players,
                "mode": mode,
                "tag": tag,
                "min_score": min_score,
            },
            "meta": {
                "source": "snapshot",
                "count": len(items),
                "widened": widened,
                "excluded_appids": sorted(excluded),
                "snapshot": snapshot,
            },
            "markdown_preview": render.demo_radar_markdown(
                items, max_age_days, horror, players, mode, tag=tag, widened=widened, snapshot_built_at=snapshot.get("built_at")
            ),
        }
    finally:
        conn.close()


def tonight_playbook() -> str:
    return (
        "请最多用一轮回复询问四个问题：人数、恐怖接受度、预算（免费/Demo、50元以内或不限）和游玩时长（短局/一两个小时/不限时）；"
        "如有偏好类型（独立/生存/肉鸽等）一并传入 tag。随后调用 recommend_coop_games 并设置 confirmed=True，"
        "直接展示 markdown_preview：按 Steam 九档分组、鉴赏家/玩家双轨理由和避雷榜。"
        "用户说某款玩过或不好玩时调用 log_play，之后的推荐会自动排除。"
    )


if mcp is not None:
    recommend_coop_games = mcp.tool()(recommend_coop_games)
    discover_potential_demos = mcp.tool()(discover_potential_demos)
    get_game_card = mcp.tool()(get_game_card)
    resolve_game = mcp.tool()(resolve_game)
    log_play = mcp.tool()(log_play)
    unlog_play = mcp.tool()(unlog_play)
    list_play_log = mcp.tool()(list_play_log)
    recommendation_stats = mcp.tool()(recommendation_stats)
    tonight_playbook = mcp.prompt()(tonight_playbook)


def main() -> None:
    if mcp is None:
        raise RuntimeError("FastMCP is unavailable. Install the optional MCP dependency with `pip install 'mcp[cli]'`.") from _MCP_IMPORT_ERROR
    mcp.run()


if __name__ == "__main__":
    main()
