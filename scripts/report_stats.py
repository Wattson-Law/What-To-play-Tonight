"""Print recommendation-quality stats (pick rate, rerolls, winning ranks) from the bot's cloud state.

The KOOK bot keeps every group vote in the bot-state branch (state/user_log.json). The repo
is public, so this reads it without a token:

    python scripts/report_stats.py                     # all groups, last 30 days
    python scripts/report_stats.py --days 0            # everything the log still keeps
    python scripts/report_stats.py --scope guild:123   # one group
    python scripts/report_stats.py --json              # the numbers, for scripts
    python scripts/report_stats.py --state data/user_log.json
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from coop_night_picker import render, state_store, stats  # noqa: E402

DEFAULT_STATE_URL = (
    f"https://raw.githubusercontent.com/{state_store.DEFAULT_STATE_REPO}/"
    f"{state_store.DEFAULT_STATE_BRANCH}/{state_store.DEFAULT_STATE_PATH}"
)


def load_state(source: str) -> dict:
    """The normalized state from a URL or a file. A missing bot-state branch means nothing was recorded yet."""
    if source.startswith(("http://", "https://")):
        request = urllib.request.Request(source, headers={"User-Agent": "coop-night-picker-stats"})
        try:
            with urllib.request.urlopen(request, timeout=20) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
            raw = {}
    else:
        raw = json.loads(Path(source).read_text(encoding="utf-8"))
    return state_store.normalize_state(raw)


def report(state: dict, *, scope: str = "*", days: float | None = 30) -> dict:
    """stats.compute() for one scope or all of them, plus a per-scope breakdown when all."""
    buckets = state.get("scopes") or {}
    chosen = buckets if scope == "*" else {scope: buckets.get(scope) or {}}

    def compute(selection: dict) -> dict:
        return stats.compute(
            {key: bucket.get("vote_log") or [] for key, bucket in selection.items()},
            {key: bucket.get("records") or [] for key, bucket in selection.items()},
            days=days,
        )

    result = compute(chosen)
    if scope == "*":
        by_scope = {}
        for key in sorted(chosen):
            per = compute({key: chosen[key]})
            if per["lists"]:
                by_scope[key] = {k: per[k] for k in ("lists", "rerolls", "picks", "nights", "nights_with_pick")}
        result["by_scope"] = by_scope
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--state", default=DEFAULT_STATE_URL, help="URL or path of user_log.json (default: the bot-state branch)")
    parser.add_argument("--scope", default="*", help="one scope key such as guild:123, or * for all (default)")
    parser.add_argument("--days", type=float, default=30, help="look-back window in days; 0 means everything kept")
    parser.add_argument("--json", action="store_true", help="print the numbers as JSON")
    args = parser.parse_args(argv)

    result = report(load_state(args.state), scope=args.scope, days=args.days or None)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    title = "全部分组推荐统计" if args.scope == "*" else f"{args.scope} 推荐统计"
    print(render.stats_markdown(result, title=title))
    for key, per in (result.get("by_scope") or {}).items():
        print(
            f"  {key}: {per['lists']} 批 / 换一批 {per['rerolls']} / 选中 {per['picks']} / "
            f"{per['nights_with_pick']}/{per['nights']} 晚有选中"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
