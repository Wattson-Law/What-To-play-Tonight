"""Follow-ups on the last list: "都玩过了，换一批", positions, names, nicknames, and how long a list counts.

On 2026-12-06 a group answered its list 23 minutes later with "@What to play 都玩过了，换一批" and got
"没识别到具体哪款游戏": the list only counted for 15 minutes, even for messages addressed to the bot.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

from coop_night_picker import db, kook_bot, llm, server

REAL_CLIENT = httpx.Client


def feedback(text: str) -> dict:
    intent = kook_bot.parse_intent_from_text(text)
    assert intent["action"] == "feedback", intent
    return intent


class ParseFollowupTest(unittest.TestCase):
    def test_the_whole_list(self):
        for text, status in (
            ("都玩过了，换一批", "played"),
            ("全玩过了", "played"),
            ("这些都玩过了", "played"),
            ("这6个都打过", "played"),
            ("6个都玩过了", "played"),
            ("哈哈我们之前都玩过了", "played"),
            ("一个都不想玩，换一批", "avoided"),
            ("都不想玩", "avoided"),
        ):
            intent = feedback(text)
            self.assertEqual(intent["status"], status, text)
            self.assertTrue(intent["is_batch"] or intent["weak_batch"], text)
            self.assertEqual((intent["indices"], intent["name_guess"]), ([], ""), text)
        self.assertTrue(feedback("都玩过了，换一批")["wants_reroll"])

    def test_positions(self):
        for text, indices in (
            ("第2个不好玩", [2]),
            ("第一个和第三个玩过了", [1, 3]),
            ("1和3都玩过了", [1, 3]),
            ("2、3不好玩", [2, 3]),
            ("2不好玩", [2]),
            ("前两个玩过了", [1, 2]),
            ("最后一个不好玩", [-1]),
            ("后两个都玩过了", [-2, -1]),
        ):
            self.assertEqual(feedback(text)["indices"], indices, text)

    def test_numbers_that_are_not_positions(self):
        self.assertEqual(feedback("第一次玩这个，不好玩")["indices"], [])
        self.assertEqual(feedback("然后两个都不好玩")["indices"], [])
        intent = feedback("三国杀玩过了")
        self.assertEqual((intent["indices"], intent["name_guess"]), ([], "三国杀"))

    def test_a_named_game_keeps_its_name(self):
        intent = feedback("浣熊模拟器我们都玩过了")
        self.assertTrue(intent["weak_batch"])
        self.assertFalse(intent["is_batch"])
        self.assertEqual(intent["name_guess"], "浣熊模拟器")

    def test_more_ways_to_ask_for_another_batch(self):
        for text in ("换一批", "再来一批", "下一批", "有没有别的", "来点新的", "换换"):
            self.assertEqual(kook_bot.parse_intent_from_text(text)["action"], "reroll", text)

    def test_a_new_condition_makes_it_a_new_request(self):
        intent = kook_bot.parse_intent_from_text("有没有其他4人的")
        self.assertEqual((intent["action"], intent["params"]["players"]), ("recommend", 4))
        self.assertEqual(kook_bot.parse_intent_from_text("来点新的，不要恐怖")["params"]["horror"], "none")


class FollowupSessionTest(unittest.TestCase):
    """A bot session over a snapshot of nine games, three to a list."""

    GAMES = [
        (3001, "超级鸡马"),
        (3002, "Let's Duck! Demo"),
        (3003, "浣熊模拟器"),
        (3004, "Among Us"),
        (3005, "胡闹厨房2"),
        (3006, "R.E.P.O."),
        (3007, "致命公司"),
        (3008, "猛兽派对"),
        (3009, "PITCHFORK Demo"),
    ]

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = Path(tmp.name) / "games.sqlite"
        conn = db.init_db(db_path)
        for rank, (appid, name) in enumerate(self.GAMES):
            db.upsert_game(
                conn,
                {
                    "appid": appid,
                    "name": name,
                    "online_coop": 1,
                    "is_free": 1,
                    "review_score": 8,
                    "review_tier_zh": "特别好评",
                    "positive_pct": 98.0 - rank,
                    "curator_count": 1,
                    "curators_json": ["UP鉴游组"],
                },
            )
        conn.close()
        env = {"COOP_NIGHT_PICKER_DISABLE_CLOUD": "1", "LLM_API_KEY": "", "LLM_BASE_URL": "", "LLM_MODEL": ""}
        for patcher in (
            mock.patch.object(server, "DB_PATH", db_path),
            mock.patch.object(server, "DEFAULT_DB_PATH", db_path),
            mock.patch.object(server, "USER_LOG_PATH", Path(tmp.name) / "user_log.json"),
            mock.patch.dict(os.environ, env),
            # No live Steam search: a name nobody can resolve stays unresolved.
            mock.patch.object(server, "resolve_game", lambda query, limit=5: {"status": "ok", "items": []}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.clock = 1_000_000.0
        clock = mock.patch.object(kook_bot.time, "time", lambda: self.clock)
        clock.start()
        self.addCleanup(clock.stop)
        self.session = kook_bot.KookBotSession(cooldown_sec=0.0)

    def say(self, text: str, *, mentioned: bool = True, after_minutes: float = 0.0) -> str | None:
        self.clock += after_minutes * 60
        prefix = "@What to play " if mentioned else ""
        return self.session.handle_message("ch", prefix + text, is_mentioned=mentioned, scope="guild:g")

    def recorded(self) -> dict[int, str]:
        return {r["appid"]: r["status"] for r in server.list_play_log(scope="guild:g")["records"]}

    def test_all_played_twenty_three_minutes_later_records_the_list_and_shows_new_games(self):
        first = self.say("4人联机")
        for name in ("超级鸡马", "Let's Duck! Demo", "浣熊模拟器"):
            self.assertIn(name, first)

        reply = self.say("都玩过了，换一批", after_minutes=23)

        self.assertIn("已云端记录这 3 款", reply)
        self.assertIn("Among Us", reply)  # the next batch
        self.assertEqual(self.recorded(), {3001: "played", 3002: "played", 3003: "played"})

    def test_all_played_without_asking_still_shows_new_games(self):
        self.say("4人联机")
        reply = self.say("这些都玩过了")
        self.assertIn("Among Us", reply)

    def test_another_batch_after_a_while_skips_the_list_on_screen(self):
        self.say("4人联机")
        reply = self.say("换一批", after_minutes=40)
        self.assertIn("Among Us", reply)
        self.assertNotIn("超级鸡马", reply)
        self.assertEqual(self.recorded(), {})

    def test_without_a_mention_an_old_list_is_left_alone(self):
        # Plain chat 20 minutes on is not taken as feedback; within 15 minutes it is (test_p0_features).
        self.say("4人联机")
        self.assertIsNone(self.say("都玩过了", mentioned=False, after_minutes=20))
        self.assertEqual(self.recorded(), {})

    def test_this_one_means_the_first_game_only_while_the_list_is_fresh(self):
        self.say("4人联机")
        reply = self.say("这个不好玩", after_minutes=20)
        self.assertIn("没听出说的是哪一款", reply)
        self.assertEqual(self.recorded(), {})

    def test_positions(self):
        self.say("4人联机")
        self.say("1和3都玩过了")
        self.assertEqual(self.recorded(), {3001: "played", 3003: "played"})

    def test_a_named_game_with_dou_is_only_that_game(self):
        self.say("4人联机")
        self.say("浣熊模拟器我们都玩过了")
        self.assertEqual(self.recorded(), {3003: "played"})

    def test_a_game_outside_the_list_with_dou_is_looked_up_not_the_whole_list(self):
        self.say("4人联机")
        found = {"status": "ok", "items": [{"appid": 3004, "name": "Among Us"}]}
        with mock.patch.object(server, "resolve_game", lambda query, limit=5: found if query == "Among Us" else {"items": []}):
            self.say("Among Us 我们都玩过了")
        self.assertEqual(self.recorded(), {3004: "played"})
        reply = self.say("双人成行我们都玩过了")  # nothing found: ask, never fall back to the whole list
        self.assertIn("没听出说的是哪一款", reply)
        self.assertEqual(self.recorded(), {3004: "played"})

    def test_a_search_hit_with_another_name_is_not_taken(self):
        # Steam's search answers almost anything; "次玩" once came out of "第一次玩这个".
        self.say("4人联机")
        unrelated = {"status": "ok", "items": [{"appid": 9999, "name": "Totally Different"}]}
        with mock.patch.object(server, "resolve_game", lambda query, limit=5: unrelated):
            reply = self.say("双人成行玩过了")
            self.assertIn("没听出说的是哪一款", reply)
            self.say("第一次玩这个，不好玩")  # "这个" right after the list: its first game, no search
        self.assertEqual(self.recorded(), {3001: "avoided"})

    def test_last_one_counts_from_the_end(self):
        self.say("4人联机")
        self.say("最后一个不好玩")
        self.assertEqual(self.recorded(), {3003: "avoided"})

    def test_no_list_at_all(self):
        reply = self.say("都玩过了，换一批")
        self.assertIn("没有上一批推荐的记录", reply)
        self.assertEqual(self.recorded(), {})

    def test_undo_takes_back_the_whole_batch_then_single_records(self):
        self.say("4人联机")
        self.say("都玩过了")
        reply = self.say("撤销")
        self.assertIn("已撤销刚才一起记录的 3 款", reply)
        self.assertEqual(self.recorded(), {})
        self.say("第2个不好玩", after_minutes=1)
        self.say("第3个也不好玩", after_minutes=1)
        self.say("撤销", after_minutes=1)
        self.assertEqual(set(self.recorded()), {3005})  # the newer single record went; the first stays

    def test_a_nickname_is_matched_by_the_llm(self):
        seen = []

        def handler(request):
            body = json.loads(request.content)
            seen.append(body["messages"][1]["content"])
            return httpx.Response(200, json={"choices": [{"message": {"content": '{"items": [2]}'}}]})

        self.say("4人联机")
        llm_env = {"LLM_API_KEY": "sk", "LLM_BASE_URL": "https://llm.example/v1", "LLM_MODEL": "m"}
        transport = lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(handler), **kw)  # noqa: E731
        with mock.patch.dict(os.environ, llm_env), mock.patch.object(llm.httpx, "Client", transport):
            reply = self.say("那个鸭子的玩过了")
        self.assertIn("Let's Duck! Demo", reply)
        self.assertEqual(self.recorded(), {3002: "played"})
        [prompt] = seen
        self.assertIn("1. 超级鸡马\n2. Let's Duck! Demo\n3. 浣熊模拟器", prompt)
        self.assertIn("群友：那个鸭子的玩过了", prompt)

    def test_without_an_llm_a_nickname_is_not_guessed(self):
        self.say("4人联机")
        reply = self.say("那个鸭子的玩过了")
        self.assertIn("没听出说的是哪一款", reply)
        self.assertEqual(self.recorded(), {})


class LlmTargetsTest(unittest.TestCase):
    def test_positions_are_checked(self):
        replies = iter(['{"items": [3, "1", 9, true, 3]}', '{"items": []}', "not json", '{"items": "all"}'])

        def handler(request):
            return httpx.Response(200, json={"choices": [{"message": {"content": next(replies)}}]})

        env = {"LLM_API_KEY": "sk", "LLM_BASE_URL": "https://llm.example/v1", "LLM_MODEL": "m"}
        transport = lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(handler), **kw)  # noqa: E731
        with mock.patch.dict(os.environ, env), mock.patch.object(llm.httpx, "Client", transport):
            names = ["A", "B", "C"]
            self.assertEqual(kook_bot.call_llm_for_targets("x", names), [3, 1])
            self.assertEqual(kook_bot.call_llm_for_targets("x", names), [])
            self.assertIsNone(kook_bot.call_llm_for_targets("x", names))
            self.assertIsNone(kook_bot.call_llm_for_targets("x", names))


if __name__ == "__main__":
    unittest.main()
