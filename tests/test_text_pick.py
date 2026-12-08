"""Picks said in chat: "就玩第2个" records the group's choice, the same record a vote win makes.

Such messages used to fall through to "几个人玩？", and in the bot's first vote rounds (2026-12-05/06)
nobody clicked a button, so 选中率 had no data at all. A pick settles the list's vote card: an open
vote closes with that game as the winner, a closed one has its result and vote_log entry replaced.
"""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from coop_night_picker import kook_bot, render, server, state_store, stats

GAMES = [
    {"appid": 101, "name": "Alpha Party"},
    {"appid": 202, "name": "Beta Raft"},
    {"appid": 303, "name": "Gamma Golf"},
]
LISTED = [g["appid"] for g in GAMES]
OFFER = {
    "scope": "guild:g1",
    "action": "recommend",
    "query": {"players": 2, "horror": "none", "budget": "any", "mode": "online"},
    "candidates": GAMES,
    "party_size": 2,
}
DECLARE_BETA = {"appid": 202, "name": "Beta Raft", "scope": "guild:g1", "candidates": LISTED}


@contextmanager
def temp_play_log():
    """A play log in a temp dir with cloud sync off: tests never touch data/ or GitHub."""
    with tempfile.TemporaryDirectory() as tmp:
        with (
            mock.patch.object(server, "USER_LOG_PATH", Path(tmp) / "user_log.json"),
            mock.patch.object(state_store, "get_default_cloud_store", return_value=None),
        ):
            yield


class FakeResp:
    def __init__(self, payload):
        self.status_code = 200
        self._payload = payload

    def json(self):
        return self._payload


class FakeKook:
    """Stands in for httpx.AsyncClient: records every POST and answers like the KOOK API."""

    def __init__(self):
        self.posts: list[tuple[str, dict]] = []

    async def post(self, url, json=None):
        self.posts.append((url.split("/api/v3/", 1)[-1], dict(json or {})))
        return FakeResp({"code": 0, "message": "操作成功", "data": {"msg_id": f"m{len(self.posts)}", "msg_timestamp": 0}})

    def find(self, path, **match):
        return [p for (u, p) in self.posts if u == path and all(p.get(k) == v for k, v in match.items())]


def vote_entry(winner=None, reason="timeout", at=1000.0, counts=(0, 0, 0), voters=0):
    return {
        "id": "v1",
        "at": at,
        "opened_at": 940.0,
        "action": "recommend",
        "trigger": "fresh",
        "reason": reason,
        "candidates": LISTED,
        "counts": list(counts),
        "voters": voters,
        "winner": winner,
        "tie": False,
        "query": {"players": 4},
    }


def pick(text):
    return kook_bot.parse_intent_from_text(text)


class ParsePickTest(unittest.TestCase):
    def test_a_position_with_a_word_of_choice(self):
        for text, index in (
            ("就玩第2个", 2),
            ("就玩第二个吧", 2),
            ("定了，第3个", 3),
            ("那就第一个", 1),
            ("那么就第2个吧", 2),
            ("还是第2个吧", 2),
            ("今晚就玩第2个", 2),
            ("玩第三个吧", 3),
            ("第2个吧", 2),
            ("选2", 2),
            ("就2号吧", 2),
        ):
            with self.subTest(text=text):
                self.assertEqual((pick(text)["action"], pick(text)["indices"]), ("pick", [index]))

    def test_a_name_needs_a_decisive_word(self):
        self.assertEqual(pick("决定玩鸭子那个")["name_guess"], "鸭子")
        self.assertEqual(pick("就玩 Lethal Company")["name_guess"], "Lethal Company")
        for text in ("就它了", "就玩这个", "定了"):
            with self.subTest(text=text):
                self.assertEqual((pick(text)["action"], pick(text)["indices"], pick(text)["name_guess"]), ("pick", [], ""))
        self.assertEqual(pick("就选第2个和第3个")["indices"], [2, 3])

    def test_what_is_not_a_pick(self):
        for text, action in (
            ("第2个", "ask"),  # no word of choice
            ("2", "ask"),
            ("4吧", "ask"),  # may answer "几个人玩？"
            ("就2吧", "ask"),
            ("选2个", "ask"),  # "choose two"
            ("第2个不错", "ask"),
            ("第2个怎么样", "ask"),
            ("第2个好玩吗", "ask"),
            ("要不第2个吧", "ask"),  # a suggestion
            ("想玩第2个", "ask"),
            ("第一次玩这个", "ask"),
            ("第2个玩过了", "feedback"),
            ("第2个不好玩", "feedback"),
            ("换一批", "reroll"),
            ("就玩恐怖的", "recommend"),  # the "name" is a condition
            ("就玩4人的", "recommend"),
            ("今晚玩生存的", "recommend"),
            ("那就玩demo吧", "recommend"),
        ):
            with self.subTest(text=text):
                self.assertEqual(pick(text)["action"], action)


class SessionPickTest(unittest.TestCase):
    def setUp(self):
        self.session = kook_bot.KookBotSession(cooldown_sec=0.0)
        result = {"status": "ok", "markdown_preview": "**🎮 今晚玩什么 · 筛选结果**", "recommended": [dict(g) for g in GAMES]}
        with mock.patch.object(server, "recommend_coop_games", return_value=result):
            self.session.handle_message_with_vote("c1", "@What to play 2人 不恐怖", True, "guild:g1")

    def say(self, text, mentioned=True, channel="c1"):
        return self.session.handle_message_with_vote(channel, text, mentioned, "guild:g1")

    def test_a_position_is_declared_to_the_vote_layer(self):
        reply, offer = self.say("@What to play 就玩第2个")
        self.assertIn("🎯 定了：今晚玩 **《Beta Raft》**", reply)
        self.assertIn("撤销 202", reply)
        self.assertEqual(offer, {"declare": DECLARE_BETA})

    def test_a_name_from_the_list(self):
        with mock.patch.object(kook_bot, "call_llm_for_targets", return_value=None) as llm_call:
            self.assertEqual(self.say("@What to play 决定玩 Gamma Golf")[1]["declare"]["appid"], 303)
            self.assertEqual(self.say("@What to play 决定玩gamma那个")[1]["declare"]["appid"], 303)
        llm_call.assert_not_called()
        with mock.patch.object(kook_bot, "call_llm_for_targets", return_value=[1]) as llm_call:
            self.assertEqual(self.say("@What to play 决定玩阿尔法那个")[1]["declare"]["appid"], 101)
        self.assertEqual(llm_call.call_args.args[1], ["Alpha Party", "Beta Raft", "Gamma Golf"])

    def test_without_an_at_only_right_after_the_list(self):
        reply, offer = self.say("就玩第2个吧", mentioned=False)
        self.assertEqual(offer["declare"]["appid"], 202, reply)
        self.session.last_rec_at["c1"] -= 20 * 60
        self.assertEqual(self.say("就玩第3个吧", mentioned=False), (None, None))
        self.assertEqual(self.say("@What to play 就玩第3个")[1]["declare"]["appid"], 303, "an @ still finds the list")

    def test_nothing_is_recorded_when_the_game_is_unclear(self):
        with mock.patch.object(kook_bot, "call_llm_for_targets", return_value=None):
            for text, expected in (
                ("@What to play 就玩第5个", "定的是哪一款"),
                ("@What to play 就它了", "定的是哪一款"),
                ("@What to play 就选第1个和第3个", "一次只记一款"),
                ("@What to play 就玩 Zeta Quest", "上一批里没找到「Zeta Quest」"),
            ):
                with self.subTest(text=text):
                    reply, offer = self.say(text)
                    self.assertIn(expected, reply)
                    self.assertIsNone(offer)

    def test_no_list_to_pick_from(self):
        reply, offer = self.say("@What to play 就玩第2个", channel="c2")
        self.assertIn("没有上一批推荐的记录", reply)
        self.assertIsNone(offer)


class DeclareTest(unittest.TestCase):
    def run_declare(self, before, decl=DECLARE_BETA, seconds=60.0):
        """Open a vote on OFFER, run ``before(votes, rnd)``, then declare; returns what the fake API and recorders saw."""

        async def scenario():
            kook = FakeKook()
            votes = kook_bot.VoteCoordinator(kook, seconds=seconds, quorum=0)
            with (
                mock.patch.object(server, "record_vote_result", return_value={"logged": True}) as record,
                mock.patch.object(server, "record_pick", return_value={"picked": decl["appid"]}) as record_pick,
            ):
                rnd = await votes.start("c1", OFFER) if before is not None else None
                if before is not None:
                    await before(votes, rnd)
                outcome = await votes.declare("c1", decl)
                await votes.shutdown()
            return outcome, kook, rnd, record, record_pick

        return asyncio.run(scenario())

    def test_an_open_vote_closes_with_the_named_game(self):
        async def one_click(votes, rnd):
            rnd.cast("u1", 101)

        outcome, kook, rnd, record, record_pick = self.run_declare(one_click)
        self.assertEqual(outcome, "closed")
        [update] = kook.find("message/update", msg_id=rnd.msg_id)
        self.assertIn("定了 · 《Beta Raft》", update["content"])
        self.assertIn("群里直接定的", update["content"])
        self.assertEqual(kook.find("message/create", type=9), [], "the bot's reply already said it")
        entry, scope, name = record.call_args.args
        self.assertEqual((entry["id"], entry["reason"], entry["winner"], entry["counts"], entry["voters"]), (rnd.vote_id, "declared", 202, [1, 0, 0], 1))
        self.assertEqual((scope, name), ("guild:g1", "Beta Raft"))
        record_pick.assert_not_called()

    def test_a_closed_vote_gets_the_named_game_as_its_winner(self):
        async def time_out(votes, rnd):
            await asyncio.sleep(0.3)

        outcome, kook, rnd, record, _ = self.run_declare(time_out, seconds=0.05)
        self.assertEqual(outcome, "redeclared")
        updates = kook.find("message/update", msg_id=rnd.msg_id)
        self.assertEqual(len(updates), 2)
        self.assertIn("没人投票", updates[0]["content"])
        self.assertIn("定了 · 《Beta Raft》", updates[1]["content"])
        first, second = (c.args[0] for c in record.call_args_list)
        self.assertEqual((first["reason"], first["winner"]), ("timeout", None))
        self.assertEqual((second["id"], second["reason"], second["winner"]), (first["id"], "declared", 202))

    def test_naming_the_vote_winner_again_changes_nothing(self):
        async def both_vote_beta(votes, rnd):
            for user in ("u1", "u2"):
                rnd.cast(user, 202)
            await votes.close(rnd.vote_id, "quorum")

        outcome, kook, rnd, record, record_pick = self.run_declare(both_vote_beta)
        self.assertEqual(outcome, "same")
        self.assertEqual(record.call_count, 1)
        record_pick.assert_not_called()

    def test_without_a_card_for_that_list_only_the_pick_is_recorded(self):
        outcome, kook, _, record, record_pick = self.run_declare(None)
        self.assertEqual(outcome, "recorded")
        record_pick.assert_called_once_with(202, "guild:g1", "Beta Raft")
        record.assert_not_called()

        async def nothing(votes, rnd):
            return None

        other_list = dict(DECLARE_BETA, candidates=[202, 303])
        outcome, kook, rnd, record, record_pick = self.run_declare(nothing, decl=other_list)
        self.assertEqual(outcome, "recorded", "the card is for another list")
        self.assertEqual(kook.find("message/update", msg_id=rnd.msg_id), [], "its vote stays open")


class PickRecordTest(unittest.TestCase):
    def test_a_declared_result_replaces_the_vote_logged_before(self):
        state = state_store.normalize_state({})
        state_store.apply_vote_result(state, "guild:g1", vote_entry())
        out = state_store.apply_vote_result(state, "guild:g1", vote_entry(winner=202, reason="declared", at=1100.0), winner_name="Beta Raft")
        self.assertEqual(out["picked"], 202)
        bucket = state["scopes"]["guild:g1"]
        [logged] = bucket["vote_log"]
        self.assertEqual((logged["reason"], logged["winner"], logged["rank"]), ("declared", 202, 2))
        [rec] = bucket["records"]
        self.assertEqual((rec["status"], rec["note"], rec["vote_id"]), ("picked", "群里说定的", "v1"))

    def test_a_pick_without_a_vote_is_a_record_only(self):
        with temp_play_log():
            server.log_play(303, "played", scope="guild:g1", name="Gamma Golf")
            self.assertEqual(server.record_pick(202, "guild:g1", "Beta Raft")["picked"], 202)
            self.assertEqual(server.record_pick(303, "guild:g1", "Gamma Golf")["kept_status"], "played")
            records = {r["appid"]: r for r in server.list_play_log(scope="guild:g1")["records"]}
            self.assertEqual((records[202]["status"], records[202]["note"]), ("picked", "群里说定的"))
            self.assertEqual(records[303]["status"], "played", "a pick never replaces 玩过/避雷")
            self.assertEqual(server.recommendation_stats("guild:g1", days=0)["lists"], 0, "no vote_log entry")

    def test_stats_tell_declared_picks_apart(self):
        declared = dict(vote_entry(winner=202, reason="declared"), at=1_796_560_000.0, opened_at=1_796_559_900.0)
        result = stats.compute({"guild:g1": [declared]}, days=None)
        self.assertEqual((result["picks"], result["declared_picks"]), (1, 1))
        self.assertIn("选中 1 次（1 次是群里直接说定的）", render.stats_markdown(result))


class PickCardTextTest(unittest.TestCase):
    def test_the_cards_say_a_pick_can_be_typed(self):
        open_card = json.dumps(render.vote_card("v1", GAMES, closes_at=1_796_560_000.0, quorum=2), ensure_ascii=False)
        self.assertIn("就玩第2个", open_card)
        silent = json.dumps(render.vote_closed_card(GAMES, [0, 0, 0], winner_index=None, voters=0, reason="timeout"), ensure_ascii=False)
        self.assertIn("就玩第N个", silent)
        replaced = json.dumps(render.vote_closed_card(GAMES, [0, 0, 0], winner_index=None, voters=0, reason="superseded"), ensure_ascii=False)
        self.assertNotIn("就玩第N个", replaced)


if __name__ == "__main__":
    unittest.main()
