"""Zero-config cloud persistence for each group's play log via a dedicated GitHub branch.

Every scope (a KOOK server, a channel or a DM) keeps one record per game: played,
avoided, wishlist, or picked (the group's choice: it won a KOOK group vote, or the group
said "就玩第2个"). Next to the records
sits a capped ``vote_log`` with one entry per group vote, picked or not, which is
the raw data for judging recommendation quality later (pick rate, which rank won).
"""
from __future__ import annotations

import base64
import json
import os
import threading
import time
from typing import Any

import httpx

DEFAULT_STATE_REPO = "Wattson-Law/What-To-play-Tonight"
DEFAULT_STATE_BRANCH = "bot-state"
DEFAULT_STATE_PATH = "state/user_log.json"

RECORD_STATUSES = ("played", "avoided", "wishlist", "picked")
# Statuses that keep a game out of later recommendations. "picked" is deliberately not one:
# winning a vote means the group wants the game, not that it should never come up again.
EXCLUDING_STATUSES = frozenset({"played", "avoided"})
VOTE_LOG_LIMIT = 200  # newest group votes kept per scope
# What put a voted list on screen: a new request, 换一批, or a new batch after a "不好玩"
# (see stats.py). Votes logged before this field existed keep "" (unknown).
VOTE_TRIGGERS = ("fresh", "reroll", "feedback")
_PICK_FIELDS = ("rank", "votes", "voters", "candidates")


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value if value is not None else "").strip()
    return int(text) if text.lstrip("-").isdigit() else None


def _clean_record(rec: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(rec, dict):
        return None
    raw_id = rec.get("appid")
    if raw_id is None or not str(raw_id).strip().isdigit():
        return None
    status = str(rec.get("status") or "").strip()
    if status not in RECORD_STATUSES:
        return None
    out: dict[str, Any] = {
        "appid": int(raw_id),
        "status": status,
        "name": str(rec.get("name") or "").strip(),
        "note": str(rec.get("note") or "").strip(),
        "updated_at": float(rec.get("updated_at") or 0.0),
    }
    if status == "picked":
        for key in _PICK_FIELDS:
            value = _as_int(rec.get(key))
            if value is not None:
                out[key] = value
        vote_id = str(rec.get("vote_id") or "").strip()
        if vote_id:
            out["vote_id"] = vote_id
    return out


def _clean_vote(entry: Any) -> dict[str, Any] | None:
    """One group vote as stored in ``vote_log``; the rank is always derived from the winner's position."""
    if not isinstance(entry, dict):
        return None
    vote_id = str(entry.get("id") or "").strip()
    try:
        at = float(entry.get("at"))
    except (TypeError, ValueError):
        return None
    raw_candidates = entry.get("candidates")
    candidates = [aid for aid in (_as_int(x) for x in (raw_candidates if isinstance(raw_candidates, list) else [])) if aid]
    if not vote_id or not candidates:
        return None
    raw_counts = entry.get("counts") if isinstance(entry.get("counts"), list) else []
    counts = [max(0, _as_int(x) or 0) for x in raw_counts[: len(candidates)]]
    counts += [0] * (len(candidates) - len(counts))
    winner = _as_int(entry.get("winner"))
    if winner not in candidates:
        winner = None
    try:
        opened_at = float(entry.get("opened_at") or at)
    except (TypeError, ValueError):
        opened_at = at
    raw_query = entry.get("query") if isinstance(entry.get("query"), dict) else {}
    query = {
        str(k): v for k, v in raw_query.items() if v is None or isinstance(v, (str, int, float, bool))
    }
    trigger = str(entry.get("trigger") or "").strip()
    return {
        "id": vote_id,
        "at": at,
        "opened_at": opened_at,
        "action": str(entry.get("action") or "recommend"),
        "trigger": trigger if trigger in VOTE_TRIGGERS else "",
        "reason": str(entry.get("reason") or ""),
        "candidates": candidates,
        "counts": counts,
        "voters": max(0, _as_int(entry.get("voters")) or 0),
        "winner": winner,
        "rank": candidates.index(winner) + 1 if winner is not None else None,
        "tie": bool(entry.get("tie")) and winner is not None,
        "query": query,
    }


def _clean_vote_log(*sources: Any, limit: int = VOTE_LOG_LIMIT) -> list[dict[str, Any]]:
    """Clean, de-duplicate by vote id (later sources win) and keep the newest ``limit`` entries."""
    by_id: dict[str, dict[str, Any]] = {}
    for items in sources:
        for item in items if isinstance(items, list) else []:
            cleaned = _clean_vote(item)
            if cleaned is not None:
                by_id[cleaned["id"]] = cleaned
    ordered = sorted(by_id.values(), key=lambda v: (v["at"], v["id"]))
    return ordered[-max(0, int(limit)) :] if limit else []


def normalize_state(raw: Any) -> dict[str, Any]:
    """Normalize legacy {'records': [...]} or v2 {'version': 2, 'scopes': {...}} into canonical v2."""
    out: dict[str, Any] = {"version": 2, "scopes": {}}
    if not isinstance(raw, dict):
        return out

    raw_scopes = raw.get("scopes")
    if isinstance(raw_scopes, dict):
        for scope_name, bucket in raw_scopes.items():
            if not isinstance(bucket, dict):
                continue
            by_id: dict[int, dict[str, Any]] = {}
            for item in bucket.get("records") or []:
                cleaned = _clean_record(item)
                if cleaned is not None:
                    prev = by_id.get(cleaned["appid"])
                    if prev is None or cleaned["updated_at"] >= prev["updated_at"]:
                        by_id[cleaned["appid"]] = cleaned
            deleted: dict[str, float] = {}
            for k, v in (bucket.get("deleted") or {}).items():
                if str(k).isdigit():
                    try:
                        deleted[str(int(k))] = float(v)
                    except (TypeError, ValueError):
                        pass
            out["scopes"][str(scope_name)] = {
                "records": sorted(by_id.values(), key=lambda x: (x["updated_at"], x["appid"])),
                "deleted": deleted,
                "vote_log": _clean_vote_log(bucket.get("vote_log")),
            }

    # Back-compat with legacy top-level "records" when "default" scope is absent
    legacy_records = raw.get("records")
    if isinstance(legacy_records, list) and legacy_records and "default" not in out["scopes"]:
        by_id = {}
        for item in legacy_records:
            cleaned = _clean_record(item)
            if cleaned is not None:
                prev = by_id.get(cleaned["appid"])
                if prev is None or cleaned["updated_at"] >= prev["updated_at"]:
                    by_id[cleaned["appid"]] = cleaned
        if by_id:
            out["scopes"]["default"] = {
                "records": sorted(by_id.values(), key=lambda x: (x["updated_at"], x["appid"])),
                "deleted": {},
                "vote_log": [],
            }

    return out


def merge_state_payloads(remote_raw: Any, local_raw: Any) -> dict[str, Any]:
    """Merge two v2 state payloads without losing concurrent updates or resurrecting deletions."""
    remote = normalize_state(remote_raw)
    local = normalize_state(local_raw)
    all_scopes = set(remote["scopes"].keys()) | set(local["scopes"].keys())
    merged_scopes: dict[str, Any] = {}

    for scope in sorted(all_scopes):
        r_bucket = remote["scopes"].get(scope) or {"records": [], "deleted": {}, "vote_log": []}
        l_bucket = local["scopes"].get(scope) or {"records": [], "deleted": {}, "vote_log": []}

        deleted: dict[str, float] = {}
        for src_del in (r_bucket.get("deleted") or {}, l_bucket.get("deleted") or {}):
            for k, ts in src_del.items():
                try:
                    ts_f = float(ts)
                except (TypeError, ValueError):
                    continue
                deleted[str(k)] = max(deleted.get(str(k), 0.0), ts_f)

        by_id: dict[int, dict[str, Any]] = {}
        for rec in r_bucket.get("records") or []:
            by_id[int(rec["appid"])] = dict(rec)
        for rec in l_bucket.get("records") or []:
            aid = int(rec["appid"])
            prev = by_id.get(aid)
            if prev is None or float(rec.get("updated_at") or 0.0) >= float(prev.get("updated_at") or 0.0):
                by_id[aid] = dict(rec)

        final_records = [
            rec
            for aid, rec in by_id.items()
            if deleted.get(str(aid), 0.0) <= float(rec.get("updated_at") or 0.0)
        ]
        final_records.sort(key=lambda x: (float(x.get("updated_at") or 0.0), int(x["appid"])))
        merged_scopes[scope] = {
            "records": final_records,
            "deleted": deleted,
            # Votes are append-only facts, so a union by vote id never loses one.
            "vote_log": _clean_vote_log(r_bucket.get("vote_log"), l_bucket.get("vote_log")),
        }

    return {"version": 2, "scopes": merged_scopes}


def apply_vote_result(
    state: dict[str, Any],
    scope: str,
    entry: dict[str, Any],
    *,
    winner_name: str = "",
    limit: int = VOTE_LOG_LIMIT,
) -> dict[str, Any]:
    """Record one finished group vote in a normalized v2 ``state`` (mutated in place).

    Every vote lands in the scope's ``vote_log``. A winner also becomes the scope's
    ``picked`` record for that game: it replaces a wishlist or an older pick, never a
    played/avoided record (those carry an exclusion the group asked for), and unlike
    them it keeps the game in later recommendations.
    """
    cleaned = _clean_vote(entry)
    if cleaned is None:
        return {"logged": False, "picked": None}
    bucket = state.setdefault("scopes", {}).setdefault(scope or "default", {"records": [], "deleted": {}, "vote_log": []})
    bucket["vote_log"] = _clean_vote_log(bucket.get("vote_log"), [cleaned], limit=limit)

    winner = cleaned["winner"]
    if winner is None:
        return {"logged": True, "picked": None}
    extra = {
        "rank": cleaned["rank"],
        "votes": cleaned["counts"][cleaned["rank"] - 1],
        "voters": cleaned["voters"],
        "candidates": len(cleaned["candidates"]),
        "vote_id": cleaned["id"],
    }
    note = "群里说定的" if cleaned["reason"] == "declared" else "群投票选中"
    return {"logged": True, **_mark_picked(bucket, winner, name=winner_name, at=cleaned["at"], note=note, extra=extra)}


def apply_pick(state: dict[str, Any], scope: str, appid: Any, *, name: str = "", at: float | None = None) -> dict[str, Any]:
    """Record a game the group said it settled on ("就玩第2个") when no vote card covers its list.

    Same record as a vote win, without a vote_log entry: stats only count lists that had a card.
    """
    aid = _as_int(appid)
    if not aid:
        return {"picked": None}
    bucket = state.setdefault("scopes", {}).setdefault(scope or "default", {"records": [], "deleted": {}, "vote_log": []})
    return _mark_picked(bucket, aid, name=name, at=time.time() if at is None else float(at), note="群里说定的")


def _mark_picked(
    bucket: dict[str, Any], appid: int, *, name: str, at: float, note: str, extra: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Make ``appid`` the scope's ``picked`` record: it replaces a wishlist or an older pick, never a
    played/avoided record (those carry an exclusion the group asked for)."""
    records = [r for r in bucket.get("records") or [] if isinstance(r, dict)]
    current = next((r for r in records if _as_int(r.get("appid")) == appid), None)
    if current is not None and current.get("status") in EXCLUDING_STATUSES:
        return {"picked": None, "kept_status": current.get("status")}
    picked = {
        "appid": appid,
        "status": "picked",
        "name": str(name or "").strip() or str((current or {}).get("name") or "").strip(),
        "note": note,
        "updated_at": at,
        **(extra or {}),
    }
    bucket["records"] = [r for r in records if _as_int(r.get("appid")) != appid] + [picked]
    bucket.setdefault("deleted", {}).pop(str(appid), None)
    return {"picked": appid}


class GitHubStateStore:
    """Persists JSON state to a dedicated orphan GitHub branch via REST API (zero external DB)."""

    def __init__(
        self,
        repo: str = DEFAULT_STATE_REPO,
        token: str = "",
        branch: str = DEFAULT_STATE_BRANCH,
        path: str = DEFAULT_STATE_PATH,
        timeout: float = 10.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.repo = repo.strip()
        self.token = token.strip()
        self.branch = branch.strip() or DEFAULT_STATE_BRANCH
        self.path = path.strip().lstrip("/") or DEFAULT_STATE_PATH
        self.timeout = timeout
        self.transport = transport
        self._sha: str | None = None
        self._lock = threading.Lock()
        self.last_error: str = ""

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "coop-night-picker-state-store",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _api(self, suffix: str) -> str:
        return f"https://api.github.com/repos/{self.repo}/{suffix.lstrip('/')}"

    def _client(self) -> httpx.Client:
        return httpx.Client(headers=self._headers(), timeout=self.timeout, transport=self.transport)

    def _pull_unlocked(self, client: httpx.Client) -> dict[str, Any] | None:
        try:
            resp = client.get(self._api(f"contents/{self.path}"), params={"ref": self.branch})
            if resp.status_code != 200:
                if resp.status_code == 404:
                    self._sha = None
                return None
            payload = resp.json()
            self._sha = payload.get("sha")
            raw_b64 = str(payload.get("content") or "")
            decoded = base64.b64decode(raw_b64).decode("utf-8")
            return normalize_state(json.loads(decoded))
        except Exception:
            return None

    def pull(self) -> dict[str, Any] | None:
        if not self.repo:
            return None
        with self._lock:
            with self._client() as client:
                return self._pull_unlocked(client)

    def _ensure_branch_unlocked(self, client: httpx.Client) -> bool:
        try:
            r = client.get(self._api(f"git/ref/heads/{self.branch}"))
            if r.status_code == 200:
                return True
            if r.status_code != 404:
                self.last_error = f"read ref HTTP {r.status_code}: {r.text[:200]}"
                return False
            # Bootstrap a clean orphan branch containing initial empty state
            init_content = json.dumps({"version": 2, "scopes": {}}, ensure_ascii=False, indent=2) + "\n"
            blob_r = client.post(
                self._api("git/blobs"),
                json={"content": init_content, "encoding": "utf-8"},
            )
            if blob_r.status_code not in {200, 201}:
                self.last_error = f"create blob HTTP {blob_r.status_code}: {blob_r.text[:200]}"
                return False
            blob_sha = blob_r.json().get("sha")
            tree_r = client.post(
                self._api("git/trees"),
                json={"tree": [{"path": self.path, "mode": "100644", "type": "blob", "sha": blob_sha}]},
            )
            if tree_r.status_code not in {200, 201}:
                self.last_error = f"create tree HTTP {tree_r.status_code}: {tree_r.text[:200]}"
                return False
            tree_sha = tree_r.json().get("sha")
            commit_r = client.post(
                self._api("git/commits"),
                json={"message": "chore(state): initialize bot-state branch", "tree": tree_sha, "parents": []},
            )
            if commit_r.status_code not in {200, 201}:
                self.last_error = f"create commit HTTP {commit_r.status_code}: {commit_r.text[:200]}"
                return False
            commit_sha = commit_r.json().get("sha")
            ref_r = client.post(
                self._api("git/refs"),
                json={"ref": f"refs/heads/{self.branch}", "sha": commit_sha},
            )
            if ref_r.status_code in {200, 201}:
                self._sha = blob_sha
                return True
            if ref_r.status_code == 422:
                return True  # another runner created the branch first
            self.last_error = f"create ref HTTP {ref_r.status_code}: {ref_r.text[:200]}"
            return False
        except Exception as exc:
            self.last_error = f"ensure branch: {type(exc).__name__}: {exc}"
            return False

    def push(self, state: dict[str, Any], message: str = "chore(state): sync play log") -> bool:
        if not self.repo or not self.token:
            self.last_error = "no repo or token configured"
            return False
        with self._lock:
            with self._client() as client:
                if not self._ensure_branch_unlocked(client):
                    return False

                to_write = normalize_state(state)
                if not self._sha:
                    remote = self._pull_unlocked(client)
                    if remote is not None:
                        to_write = merge_state_payloads(remote, to_write)

                for attempt in range(2):
                    body_text = json.dumps(to_write, ensure_ascii=False, indent=2) + "\n"
                    req_body: dict[str, Any] = {
                        "message": message,
                        "content": base64.b64encode(body_text.encode("utf-8")).decode("ascii"),
                        "branch": self.branch,
                    }
                    if self._sha:
                        req_body["sha"] = self._sha
                    try:
                        resp = client.put(self._api(f"contents/{self.path}"), json=req_body)
                    except Exception as exc:
                        self.last_error = f"PUT contents: {type(exc).__name__}: {exc}"
                        return False
                    if resp.status_code in {200, 201}:
                        new_sha = ((resp.json() or {}).get("content") or {}).get("sha")
                        if new_sha:
                            self._sha = new_sha
                        self.last_error = ""
                        return True
                    self.last_error = f"PUT contents HTTP {resp.status_code}: {resp.text[:200]}"
                    if resp.status_code in {409, 422} and attempt == 0:
                        remote = self._pull_unlocked(client)
                        if remote is not None:
                            to_write = merge_state_payloads(remote, to_write)
                        continue
                    return False
                return False


_DEFAULT_STORE: GitHubStateStore | None = None


def get_default_cloud_store() -> GitHubStateStore | None:
    """Return a configured GitHubStateStore when running in Actions or explicitly opted-in."""
    global _DEFAULT_STORE
    if os.getenv("COOP_NIGHT_PICKER_DISABLE_CLOUD") == "1":
        return None
    enabled = (
        os.getenv("GITHUB_ACTIONS") == "true"
        or os.getenv("COOP_NIGHT_PICKER_ENABLE_CLOUD_STATE") == "1"
        or bool(os.getenv("STATE_SYNC_TOKEN"))
    )
    if not enabled:
        return None
    token = (os.getenv("STATE_SYNC_TOKEN") or os.getenv("GITHUB_TOKEN") or "").strip()
    if not token:
        return None
    repo = (os.getenv("STATE_SYNC_REPO") or os.getenv("GITHUB_REPOSITORY") or DEFAULT_STATE_REPO).strip()
    branch = (os.getenv("STATE_SYNC_BRANCH") or DEFAULT_STATE_BRANCH).strip()
    path = (os.getenv("STATE_SYNC_PATH") or DEFAULT_STATE_PATH).strip()
    if _DEFAULT_STORE is None or _DEFAULT_STORE.repo != repo or _DEFAULT_STORE.token != token or _DEFAULT_STORE.branch != branch:
        _DEFAULT_STORE = GitHubStateStore(repo=repo, token=token, branch=branch, path=path)
    return _DEFAULT_STORE
