from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from . import engine

SCHEMA = """CREATE TABLE IF NOT EXISTS games (
    appid INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    type TEXT DEFAULT 'game',
    is_free INTEGER DEFAULT 0,
    has_demo INTEGER DEFAULT 0,
    demo_appid INTEGER,
    fullgame_appid INTEGER,
    price_cny REAL DEFAULT 0.0,
    discount_pct INTEGER DEFAULT 0,
    online_coop INTEGER DEFAULT 0,
    local_coop INTEGER DEFAULT 0,
    remote_play INTEGER DEFAULT 0,
    max_players INTEGER,
    horror_level TEXT DEFAULT 'none',
    review_score INTEGER DEFAULT 0,
    review_tier_zh TEXT DEFAULT '评测不足',
    total_reviews INTEGER DEFAULT 0,
    positive_pct REAL DEFAULT 0.0,
    schinese_score INTEGER,
    schinese_pct REAL,
    schinese_total INTEGER,
    short_desc TEXT,
    short_desc_zh TEXT,
    categories_json TEXT,
    tags_json TEXT,
    avoid_reasons_json TEXT,
    is_avoid INTEGER DEFAULT 0,
    header_image TEXT,
    updated_at TEXT,
    curator_count INTEGER DEFAULT 0,
    curators_json TEXT,
    coming_soon INTEGER DEFAULT 0,
    release_date TEXT,
    release_age_days INTEGER,
    current_players INTEGER DEFAULT 0,
    followers INTEGER DEFAULT 0,
    delta_ccu INTEGER DEFAULT 0,
    delta_followers INTEGER DEFAULT 0,
    recent_news_count INTEGER DEFAULT 0,
    has_schinese INTEGER DEFAULT 0,
    has_trailer INTEGER DEFAULT 0,
    has_ai_disclosure INTEGER DEFAULT 0,
    developers_json TEXT,
    publishers_json TEXT,
    potential_score REAL DEFAULT 0.0,
    is_demo_radar INTEGER DEFAULT 0,
    feeds_json TEXT
);
CREATE TABLE IF NOT EXISTS game_quotes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    appid INTEGER NOT NULL,
    recommendation_id TEXT,
    voted_up INTEGER NOT NULL,
    votes_helpful INTEGER DEFAULT 0,
    playtime_hours REAL DEFAULT 0.0,
    quote_text TEXT NOT NULL,
    dimensions_json TEXT,
    review_url TEXT NOT NULL,
    FOREIGN KEY (appid) REFERENCES games(appid)
);
CREATE TABLE IF NOT EXISTS demo_metrics_history (
    appid INTEGER NOT NULL,
    snapshot_date TEXT NOT NULL,
    current_players INTEGER DEFAULT 0,
    followers INTEGER DEFAULT 0,
    PRIMARY KEY (appid, snapshot_date)
);
CREATE TABLE IF NOT EXISTS snapshot_meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE INDEX IF NOT EXISTS idx_games_filter ON games(online_coop,horror_level,is_free,has_demo,review_score DESC);
CREATE INDEX IF NOT EXISTS idx_quotes_appid ON game_quotes(appid,voted_up);
CREATE INDEX IF NOT EXISTS idx_demo_metrics_date ON demo_metrics_history(appid,snapshot_date DESC);"""

JSON_FIELDS = {
    "categories_json",
    "tags_json",
    "avoid_reasons_json",
    "dimensions_json",
    "curators_json",
    "developers_json",
    "publishers_json",
    "feeds_json",
}


def connect(path: str | Path = "data/games.sqlite") -> sqlite3.Connection:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(p)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    return c


def init_db(conn_or_path):
    c = connect(conn_or_path) if isinstance(conn_or_path, (str, Path)) else conn_or_path
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    existing_cols = {r[1] for r in c.execute("PRAGMA table_info(games)")}
    migrations = [
        ("short_desc_zh", "TEXT"),
        ("curator_count", "INTEGER DEFAULT 0"),
        ("curators_json", "TEXT"),
        ("coming_soon", "INTEGER DEFAULT 0"),
        ("release_date", "TEXT"),
        ("release_age_days", "INTEGER"),
        ("current_players", "INTEGER DEFAULT 0"),
        ("followers", "INTEGER DEFAULT 0"),
        ("delta_ccu", "INTEGER DEFAULT 0"),
        ("delta_followers", "INTEGER DEFAULT 0"),
        ("recent_news_count", "INTEGER DEFAULT 0"),
        ("has_schinese", "INTEGER DEFAULT 0"),
        ("has_trailer", "INTEGER DEFAULT 0"),
        ("has_ai_disclosure", "INTEGER DEFAULT 0"),
        ("developers_json", "TEXT"),
        ("publishers_json", "TEXT"),
        ("potential_score", "REAL DEFAULT 0.0"),
        ("is_demo_radar", "INTEGER DEFAULT 0"),
        ("feeds_json", "TEXT"),
    ]
    for col_name, col_def in migrations:
        if col_name not in existing_cols:
            c.execute(f"ALTER TABLE games ADD COLUMN {col_name} {col_def}")
    c.commit()
    return c


def record_demo_metric(conn, appid: int, snapshot_date: str, *, current_players: int = 0, followers: int = 0) -> None:
    conn.execute(
        "INSERT INTO demo_metrics_history (appid, snapshot_date, current_players, followers) VALUES (?,?,?,?) "
        "ON CONFLICT(appid, snapshot_date) DO UPDATE SET current_players=excluded.current_players, followers=excluded.followers",
        (int(appid), str(snapshot_date), int(current_players or 0), int(followers or 0)),
    )
    conn.commit()


def get_previous_demo_metric(conn, appid: int, before_date: str) -> dict | None:
    row = conn.execute(
        "SELECT snapshot_date, current_players, followers FROM demo_metrics_history "
        "WHERE appid=? AND snapshot_date < ? ORDER BY snapshot_date DESC LIMIT 1",
        (int(appid), str(before_date)),
    ).fetchone()
    return dict(row) if row else None


def prune_demo_metrics(conn, keep_dates: int = 14) -> None:
    rows = conn.execute(
        "SELECT DISTINCT snapshot_date FROM demo_metrics_history ORDER BY snapshot_date DESC LIMIT ?",
        (max(1, int(keep_dates)),),
    ).fetchall()
    if len(rows) >= keep_dates:
        oldest_keep = rows[-1][0]
        conn.execute("DELETE FROM demo_metrics_history WHERE snapshot_date < ?", (oldest_keep,))
        conn.commit()


def _encode(d):
    return {k: (json.dumps(v, ensure_ascii=False) if k in JSON_FIELDS and not isinstance(v, str) else v) for k, v in d.items()}


def _decode(row):
    if row is None:
        return None
    d = dict(row)
    for k in JSON_FIELDS:
        if k in d and d[k]:
            try:
                d[k] = json.loads(d[k])
            except (TypeError, json.JSONDecodeError):
                pass
    return d


def upsert_game(conn, game):
    fields = [r[1] for r in conn.execute("PRAGMA table_info(games)")]
    d = {k: v for k, v in _encode(dict(game)).items() if k in fields}
    d.setdefault("name", str(d.get("appid", "")))
    cols = list(d)
    conn.execute(
        f"INSERT INTO games ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)}) "
        f"ON CONFLICT(appid) DO UPDATE SET " + ",".join(f"{k}=excluded.{k}" for k in cols if k != "appid"),
        [d[k] for k in cols],
    )
    conn.commit()


def insert_quote(conn, quote):
    d = _encode(dict(quote))
    cols = [
        k
        for k in d
        if k
        in {
            "appid",
            "recommendation_id",
            "voted_up",
            "votes_helpful",
            "playtime_hours",
            "quote_text",
            "dimensions_json",
            "review_url",
        }
    ]
    conn.execute(f"INSERT INTO game_quotes ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})", [d[k] for k in cols])
    conn.commit()


def get_game(conn, appid):
    return _decode(conn.execute("SELECT * FROM games WHERE appid=?", (appid,)).fetchone())


def search_games(conn, query, limit=20):
    return [
        _decode(r)
        for r in conn.execute("SELECT * FROM games WHERE name LIKE ? ORDER BY COALESCE(curator_count,0) DESC, review_score DESC LIMIT ?", ("%" + query + "%", limit))
    ]


def get_quotes(conn, appid: int) -> list[dict]:
    return [_decode(r) for r in conn.execute("SELECT * FROM game_quotes WHERE appid=?", (int(appid),))]


def get_snapshot_meta(conn) -> dict[str, str]:
    """Build facts written by build_snapshot.py (built_at, counts, review source). Empty for old snapshots."""
    try:
        return {str(k): str(v) for k, v in conn.execute("SELECT key, value FROM snapshot_meta")}
    except sqlite3.Error:
        return {}


def set_snapshot_meta(conn, **values) -> None:
    conn.executemany(
        "INSERT INTO snapshot_meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        [(str(k), str(v)) for k, v in values.items()],
    )
    conn.commit()


# Filter semantics live in engine.py; these names stay for existing callers.
_matches_tag = engine.tag_ok
is_playable_game = engine.is_playable


PLAYABLE_SQL = (
    "(COALESCE(coming_soon, 0)=0 OR is_free=1 OR has_demo=1)"
    " AND NOT ("
    "COALESCE(is_free, 0)=0"
    " AND COALESCE(has_demo, 0)=0"
    " AND (price_cny IS NULL OR price_cny<=0)"
    " AND COALESCE(review_score, 0)=0"
    " AND COALESCE(total_reviews, 0)=0"
    ")"
)


def candidate_rows(conn, *, avoid: bool = False) -> list[dict]:
    """All recommendable (or, with avoid=True, flagged) games. Snapshots hold a few hundred rows, so
    filtering and ranking happen in engine.py, where every entry point shares the same rules."""
    return [_decode(r) for r in conn.execute("SELECT * FROM games WHERE COALESCE(is_avoid, 0)=?", (1 if avoid else 0,))]


def recommend_games(conn, *, horror="any", budget="any", players=None, mode="online", tag=None, limit=50, session=None):
    """Games matching the group's conditions, best 'tonight fit' first (see engine.fit)."""
    criteria = engine.Criteria.build(horror=horror, budget=budget, players=players, mode=mode, tag=tag, session=session)
    rows = [r for r in candidate_rows(conn) if engine.matches(r, criteria)]
    return engine.rank(rows, criteria)[:limit]


def recommend_potential_demos(
    conn,
    *,
    max_age_days: int | None = 14,
    horror: str = "any",
    players: int | None = None,
    mode: str = "online",
    tag: str | None = None,
    min_score: float = 8.0,
    limit: int = 10,
):
    """Return high-potential recent/indie playable Demos ranked by early traction & polish score."""
    criteria = engine.Criteria.build(horror=horror, players=players, mode=mode, tag=tag)
    rows = [
        r
        for r in candidate_rows(conn)
        if (r.get("has_demo") or str(r.get("type", "")).lower() == "demo")
        and float(r.get("potential_score") or 0.0) >= float(min_score)
        and (max_age_days is None or r.get("release_age_days") is None or int(r["release_age_days"]) <= int(max_age_days))
        and engine.matches(r, criteria)
    ]
    rows.sort(
        key=lambda r: (
            -float(r.get("potential_score") or 0.0),
            -int(r.get("current_players") or 0),
            -int(r.get("followers") or 0),
            -int(r.get("review_score") or 0),
        )
    )
    return rows[:limit]


def get_avoid_list(conn, limit=20):
    return [_decode(r) for r in conn.execute(f"SELECT * FROM games WHERE is_avoid=1 AND {PLAYABLE_SQL} ORDER BY review_score ASC LIMIT ?", (limit,))]
