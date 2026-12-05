"""Recommendation-quality stats: nights, pick rate, rerolls, winning ranks, and where they surface."""
from __future__ import annotations

import asyncio
import datetime
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from coop_night_picker import kook_bot, render, server, state_store, stats

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
import report_stats  # noqa: E402

from test_group_vote import GAMES, OFFER, FakeKook, _rec_result, click_event, modules_of, temp_play_log  # noqa: E402

BJ = datetime.timezone(datetime.timedelta(hours=8))


def bj(day: int, hour: int, minute: int = 0) -> float:
    """A Beijing wall-clock time in December 2026, as a timestamp."""
    return datetime.datetime(2026, 12, day, hour, minute, tzinfo=BJ).timestamp()


def vote(vote_id, opened, *, trigger="fresh", reason="superseded", winner=None, voters=0, tie=False, candidates=(1, 2, 3)):
    counts = [0] * len(candidates)
    if winner is not None:
        counts[list(candidates).index(winner)] = max(1, voters)
    return {
        "id": vote_id,
        "at": opened + 120,
        "opened_at": opened,
        "action": "recommend",
        "trigger": trigger,
        "reason": reason,
        "candidates": list(candidates),
        "counts": counts,
        "voters": voters,
        "winner": winner,
        "tie": tie,
        "query": {"players": 4},
    }


# Three nights in one group:
#  12-04: fresh, 换一批, 不好玩 → the third list wins on rank 2; later a fresh list wins on rank 1.
#  12-05: one list, nobody votes.
#  12-06: the session runs past midnight; the 00:30 list still belongs to the 12-06 night (a tie).
NIGHTS_LOG = [
    vote("v1", bj(4, 21, 0)),
    vote("v2", bj(4, 21, 5), trigger="reroll"),
    vote("v3", bj(4, 21, 10), trigger="feedback", reason="quorum", winner=2, voters=4),
    vote("v4", bj(4, 23, 30), reason="timeout", winner=5, voters=2, candidates=(5, 6)),
    vote("v5", bj(5, 20, 0), reason="timeout"),
    vote("v6", bj(7, 0, 30), reason="quorum", winner=1, voters=2, tie=True),
]
NIGHTS_RECORDS = [
    {"appid": 2, "status": "played", "name": "Beta Raft", "note": "", "updated_at": bj(5, 22, 0)},
    {"appid": 5, "status": "picked", "name": "Echo Base", "note": "群投票选中", "updated_at": bj(4, 23, 32)},
    {"appid": 1, "status": "picked", "name": "Alpha Party", "note": "群投票选中", "updated_at": bj(7, 0, 32)},
]
AFTER = bj(7, 1, 30)


class NightTest(unittest.TestCase):
    def test_a_night_lasts_until_six_the_next_morning(self):
        self.assertEqual(stats.night_of(bj(4, 21)), "2026-12-04")
        self.assertEqual(stats.night_of(bj(5, 1, 30)), "2026-12-04", "past midnight is still the same night")
        self.assertEqual(stats.night_of(bj(5, 5, 59)), "2026-12-04")
        self.assertEqual(stats.night_of(bj(5, 6, 0)), "2026-12-05")


class ComputeTest(unittest.TestCase):
    def compute(self, **kwargs):
        return stats.compute({"guild:g1": NIGHTS_LOG}, {"guild:g1": NIGHTS_RECORDS}, now=AFTER, **kwargs)

    def test_pick_rate_rerolls_and_lists_before_a_pick(self):
        s = self.compute()
        self.assertEqual((s["lists"], s["picks"], s["rerolls"]), (6, 3, 2))
        self.assertEqual(s["triggers"], {"fresh": 4, "reroll": 1, "feedback": 1, "unknown": 0})
        self.assertEqual(s["pick_rate"], 0.5)
        self.assertEqual((s["nights"], s["nights_with_pick"], s["night_pick_rate"]), (3, 2, 0.6667))
        self.assertEqual(s["rerolls_per_night"], 0.67)
        # v3 took three lists (v1, v2, v3); after a pick the next decision starts over: v4 and v6 took one each.
        self.assertEqual(s["lists_per_pick"], 1.67)
        self.assertEqual((s["first_list_picks"], s["first_list_pick_rate"]), (2, 0.6667))

    def test_winning_ranks_turnout_and_follow_through(self):
        s = self.compute()
        self.assertEqual(s["rank_counts"], {"1": 2, "2": 1})
        self.assertEqual(s["top1_share"], 0.6667)
        self.assertEqual(s["reasons"], {"quorum": 2, "superseded": 2, "timeout": 2})
        self.assertEqual(s["avg_voters"], 2.0, "superseded cards do not count: (4 + 2 + 0 + 2) / 4")
        self.assertEqual((s["silent_votes"], s["ties"]), (1, 1))
        self.assertEqual(s["picked_then_played"], 1, "Beta Raft was marked played after it won")
        self.assertEqual(
            s["top_picks"],
            [
                {"appid": 1, "name": "Alpha Party", "picks": 1},
                {"appid": 2, "name": "Beta Raft", "picks": 1},
                {"appid": 5, "name": "Echo Base", "picks": 1},
            ],
        )

    def test_the_window_only_counts_votes_opened_inside_it(self):
        s = self.compute(days=1)
        self.assertEqual((s["lists"], s["picks"], s["nights"]), (1, 1, 1))
        self.assertEqual(s["days"], 1.0)
        everything = self.compute(days=None)
        self.assertEqual((everything["lists"], everything["days"], everything["since"]), (6, None, None))

    def test_votes_logged_before_triggers_existed_are_not_rerolls(self):
        legacy = [dict(vote("old", bj(4, 21)), trigger="")]
        s = stats.compute({"g": legacy}, now=AFTER)
        self.assertEqual((s["triggers"]["unknown"], s["rerolls"]), (1, 0))

    def test_nothing_logged_gives_no_rates_rather_than_zero(self):
        s = stats.compute({}, now=AFTER)
        self.assertEqual((s["lists"], s["nights"], s["scopes"]), (0, 0, 0))
        self.assertIsNone(s["pick_rate"])
        self.assertIsNone(s["night_pick_rate"])
        self.assertIsNone(s["lists_per_pick"])

    def test_nights_belong_to_their_group(self):
        s = stats.compute({"a": [vote("x", bj(4, 21))], "b": [vote("y", bj(4, 21))]}, now=AFTER)
        self.assertEqual((s["nights"], s["scopes"]), (2, 2))


class StatsMarkdownTest(unittest.TestCase):
    def test_the_reply_spells_out_the_numbers(self):
        text = render.stats_markdown(stats.compute({"g": NIGHTS_LOG}, {"g": NIGHTS_RECORDS}, now=AFTER))
        self.assertIn("📊 **本群推荐统计（近 30 天）**", text)
        self.assertIn("开黑 3 晚，2 晚投出了要玩的游戏（选中率 67%）", text)
        self.assertIn("推荐了 6 批：新条件 4 批，换一批 1 次，说不好玩后重推 1 次（平均每晚换 0.67 次）", text)
        self.assertIn("选中 3 次：平均看 1.67 批才定下，第一批就选中 2 次；每批的选中率 50%", text)
        self.assertIn("胜出名次：第1名 2 次 · 第2名 1 次（榜首胜出 67%）", text)
        self.assertIn("最常选中：《Alpha Party》 1 次、《Beta Raft》 1 次、《Echo Base》 1 次", text)
        self.assertIn("选中后标了玩过：1/3", text)
        self.assertIn("投完的 4 次里平均 2 人参与；没人投 1 次，平票 1 次", text)
        self.assertNotIn("早期记录", text)

    def test_empty_and_legacy_logs_say_so(self):
        empty = render.stats_markdown(stats.compute({}, now=AFTER, days=None))
        self.assertIn("全部记录", empty)
        self.assertIn("还没有群投票记录", empty)
        legacy = render.stats_markdown(stats.compute({"g": [dict(vote("old", bj(4, 21)), trigger="")]}, now=AFTER))
        self.assertIn("另有 1 批是早期记录", legacy)


class TriggerRecordingTest(unittest.TestCase):
    def test_the_state_store_keeps_known_triggers_only(self):
        entry = vote("v1", bj(4, 21), trigger="reroll", reason="quorum", winner=2, voters=2)
        state = state_store.normalize_state({})
        state_store.apply_vote_result(state, "g", entry)
        state_store.apply_vote_result(state, "g", dict(entry, id="v2", trigger="bogus"))
        again = state_store.normalize_state(json.loads(json.dumps(state)))
        self.assertEqual([v["trigger"] for v in again["scopes"]["g"]["vote_log"]], ["reroll", ""])

    def test_each_offer_says_what_brought_the_list(self):
        session = kook_bot.KookBotSession(cooldown_sec=0.0)
        second = [{"appid": 404, "name": "Delta"}, {"appid": 505, "name": "Echo"}]
        third = [{"appid": 606, "name": "Foxtrot"}, {"appid": 707, "name": "Golf"}]
        with (
            mock.patch.object(server, "recommend_coop_games", side_effect=[_rec_result(GAMES), _rec_result(second), _rec_result(third)]),
            mock.patch.object(server, "log_play", return_value={"name": "Delta"}),
        ):
            _, offer = session.handle_message_with_vote("c1", "@What to play 4人 不恐怖", True, "guild:g1")
            self.assertEqual(offer["trigger"], "fresh")
            _, offer = session.handle_message_with_vote("c1", "换一批", False, "guild:g1")
            self.assertEqual(offer["trigger"], "reroll")
            _, offer = session.handle_message_with_vote("c1", "第1个不好玩，推荐点别的", False, "guild:g1")
            self.assertEqual(offer["trigger"], "feedback")

    def test_the_logged_vote_carries_the_trigger(self):
        async def scenario():
            kook = FakeKook()
            votes = kook_bot.VoteCoordinator(kook, seconds=60, quorum=0)
            with mock.patch.object(server, "record_vote_result", return_value={"logged": True}) as record:
                rnd = await votes.start("c1", dict(OFFER, trigger="reroll"))
                card = json.loads(kook.find("message/create", type=10)[0]["content"])
                values = [m["accessory"]["value"] for m in modules_of(card) if m["type"] == "section"]
                for user in ("u1", "u2"):  # a party of 2 reaches the quorum
                    await votes.handle_click(kook_bot.parse_button_click(click_event(values[0], user_id=user, msg_id=rnd.msg_id)))
                await votes.shutdown()
            return record

        record = asyncio.run(scenario())
        entry = record.call_args.args[0]
        self.assertEqual((entry["trigger"], entry["winner"]), ("reroll", 101))


class StatsSurfacesTest(unittest.TestCase):
    def test_the_stats_command_answers_with_or_without_an_at(self):
        session = kook_bot.KookBotSession(cooldown_sec=0.0)
        with temp_play_log():
            for entry in NIGHTS_LOG:
                server.record_vote_result(entry, "guild:g1")
            with mock.patch.object(stats.time, "time", return_value=AFTER):
                reply = session.handle_message("c1", "@What to play 统计", True, "guild:g1")
                self.assertIn("本群推荐统计", reply)
                self.assertIn("开黑 3 晚，2 晚投出了要玩的游戏", reply)
                self.assertIn("选中率", session.handle_message("c1", "选中率", False, "guild:g1"))
                self.assertIn("还没有群投票记录", session.handle_message("c2", "推荐统计", False, "guild:other"))
            self.assertIsNone(session.handle_message("c3", "数据", False, "guild:g1"), "short words need an @")

    def test_recommendation_stats_for_one_group_or_all(self):
        with temp_play_log():
            for entry in NIGHTS_LOG[:3]:
                server.record_vote_result(entry, "guild:g1")
            server.record_vote_result(vote("w1", bj(4, 22), reason="quorum", winner=3, voters=3), "guild:g2")
            with mock.patch.object(stats.time, "time", return_value=AFTER):
                one = server.recommendation_stats("guild:g1")
                both = server.recommendation_stats("*", days=0)
        self.assertEqual((one["scope"], one["lists"], one["picks"]), ("guild:g1", 3, 1))
        self.assertIn("本群推荐统计", one["markdown"])
        self.assertEqual((both["lists"], both["picks"], both["scopes"], both["days"]), (4, 2, 2, None))
        self.assertIn("全部分组推荐统计（全部记录）", both["markdown"])

    def test_the_report_script_reads_a_state_file(self):
        state = state_store.normalize_state({})
        for entry in NIGHTS_LOG:
            state_store.apply_vote_result(state, "guild:g1", entry)
        state_store.apply_vote_result(state, "guild:g2", vote("w1", bj(4, 22), reason="quorum", winner=3, voters=3))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "user_log.json"
            path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
            with mock.patch.object(stats.time, "time", return_value=AFTER):
                out = io.StringIO()
                with redirect_stdout(out):
                    self.assertEqual(report_stats.main(["--state", str(path), "--json"]), 0)
                numbers = json.loads(out.getvalue())
                text = io.StringIO()
                with redirect_stdout(text):
                    report_stats.main(["--state", str(path), "--days", "0"])
        self.assertEqual((numbers["lists"], numbers["picks"]), (7, 4))
        self.assertEqual(sorted(numbers["by_scope"]), ["guild:g1", "guild:g2"])
        self.assertEqual(numbers["by_scope"]["guild:g2"], {"lists": 1, "rerolls": 0, "picks": 1, "nights": 1, "nights_with_pick": 1})
        self.assertIn("全部分组推荐统计（全部记录）", text.getvalue())
        self.assertIn("guild:g1: 6 批 / 换一批 2 / 选中 3 / 2/3 晚有选中", text.getvalue())


if __name__ == "__main__":
    unittest.main()
