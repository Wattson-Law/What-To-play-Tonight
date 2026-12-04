"""KOOK group vote: card JSON, button-click parsing, tallying and ties, the picked record, and the bot wiring."""
from __future__ import annotations

import asyncio
import datetime
import json
import os
import shutil
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

import httpx

from coop_night_picker import kook_bot, render, server, state_store

GAMES = [
    {"appid": 101, "name": "Alpha Party"},
    {"appid": 202, "name": "Beta Raft"},
    {"appid": 303, "name": "Gamma Golf"},
]
OFFER = {
    "scope": "guild:g1",
    "action": "recommend",
    "query": {"players": 2, "horror": "none", "budget": "any", "mode": "online"},
    "candidates": GAMES,
    "party_size": 2,
}


def click_event(value, user_id="u1", channel_id="c1", msg_id="card-1", bot=False):
    """The message_btn_click event from https://developer.kookapp.cn/doc/event/user, filled in."""
    return {
        "type": 255,
        "channel_type": "PERSON",
        "target_id": "999",
        "author_id": "1",
        "content": "[系统消息]",
        "msg_id": "sys-1",
        "msg_timestamp": 1611559482954,
        "nonce": "",
        "extra": {
            "type": "message_btn_click",
            "body": {
                "value": value,
                "msg_id": msg_id,
                "user_id": user_id,
                "target_id": channel_id,
                "user_info": {"id": user_id, "username": "friend", "bot": bot},
            },
        },
    }


def vote_entry(winner=202, counts=(1, 2, 0), voters=3, vote_id="v1", at=1000.0, reason="quorum", tie=False):
    return {
        "id": vote_id,
        "at": at,
        "opened_at": at - 60,
        "action": "recommend",
        "reason": reason,
        "candidates": [g["appid"] for g in GAMES],
        "counts": list(counts),
        "voters": voters,
        "winner": winner,
        "tie": tie,
        "query": {"players": 4, "horror": "none", "tag": None},
    }


@contextmanager
def temp_play_log():
    """A play log in a temp dir with cloud sync off: tests never touch data/ or GitHub."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "user_log.json"
        with (
            mock.patch.object(server, "USER_LOG_PATH", path),
            mock.patch.object(state_store, "get_default_cloud_store", return_value=None),
        ):
            yield path


@contextmanager
def bundled_snapshot_copy():
    """As in tests/test_curators.py: recommend from a temp copy, so data/games.sqlite is never rewritten."""
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "games.sqlite"
        shutil.copyfile(server.DEFAULT_DB_PATH, copy)
        with (
            mock.patch.multiple(server, DB_PATH=copy, USER_LOG_PATH=Path(tmp) / "user_log.json"),
            mock.patch.object(state_store, "get_default_cloud_store", return_value=None),
        ):
            yield copy


class FakeResp:
    def __init__(self, payload, status_code=200):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class FakeKook:
    """Stands in for httpx.AsyncClient: records every POST and answers like the KOOK API."""

    def __init__(self, reject_cards=False):
        self.posts: list[tuple[str, dict]] = []
        self.reject_cards = reject_cards
        self._next_id = 0

    async def post(self, url, json=None):
        payload = dict(json or {})
        self.posts.append((url.split("/api/v3/", 1)[-1], payload))
        if self.reject_cards and payload.get("type") == 10:
            return FakeResp({"code": 40000, "message": "卡片消息格式不正确", "data": []})
        self._next_id += 1
        return FakeResp({"code": 0, "message": "操作成功", "data": {"msg_id": f"m{self._next_id}", "msg_timestamp": 0}})

    def find(self, path, **match):
        return [p for (u, p) in self.posts if u == path and all(p.get(k) == v for k, v in match.items())]


def modules_of(card):
    return [m for c in card for m in c["modules"]]


def section_texts(card):
    return [m["text"]["content"] for m in modules_of(card) if m["type"] == "section"]


class VoteCardTest(unittest.TestCase):
    def test_vote_card_has_one_return_val_button_per_game_in_list_order(self):
        closes_at = time.time() + 180
        card = render.vote_card("abc123", GAMES, closes_at=closes_at, quorum=4)

        json.dumps(card, ensure_ascii=False)  # sent as a JSON string with type 10
        self.assertEqual([c["type"] for c in card], ["card"])
        modules = modules_of(card)
        self.assertLessEqual(len(modules), 50)
        self.assertEqual(modules[0]["type"], "header")
        self.assertEqual(modules[0]["text"]["type"], "plain-text")
        self.assertLessEqual(len(modules[0]["text"]["content"]), 100)

        sections = [m for m in modules if m["type"] == "section"]
        self.assertEqual(len(sections), len(GAMES))
        for number, (section, game) in enumerate(zip(sections, GAMES), 1):
            self.assertIn(f"{number}. 《{game['name']}》", section["text"]["content"])
            self.assertEqual(section["mode"], "right", "KOOK only allows a button accessory on the right")
            button = section["accessory"]
            self.assertEqual(button["type"], "button")
            self.assertEqual(button["click"], "return-val")
            self.assertIsInstance(button["value"], str)
            self.assertEqual(render.decode_vote_value(button["value"]), ("abc123", game["appid"]))

        context = next(m for m in modules if m["type"] == "context")["elements"][0]["content"]
        deadline = datetime.datetime.fromtimestamp(closes_at, datetime.timezone(datetime.timedelta(hours=8)))
        self.assertIn(deadline.strftime("%H:%M"), context, "deadline shown in Beijing time")
        self.assertIn("4 人投完", context)

    def test_closed_card_drops_buttons_and_marks_the_winner(self):
        won = render.vote_closed_card(GAMES, [1, 3, 0], winner_index=1, voters=4, reason="quorum")
        self.assertFalse(any("accessory" in m for m in modules_of(won)), "a finished vote shows no buttons")
        header = modules_of(won)[0]["text"]["content"]
        self.assertIn("Beta Raft", header)
        self.assertIn("胜出", header)
        texts = section_texts(won)
        self.assertTrue(texts[1].startswith("🏆 ") and "3 票" in texts[1])
        self.assertFalse(texts[0].startswith("🏆"))
        self.assertIn("已记为本群「选中」", json.dumps(won, ensure_ascii=False))

        tied = render.vote_closed_card(GAMES, [2, 2, 0], winner_index=0, voters=4, reason="timeout", tie=True)
        self.assertIn("平票按推荐顺序取靠前的", json.dumps(tied, ensure_ascii=False))

        replaced = render.vote_closed_card(GAMES, [1, 0, 0], winner_index=None, voters=1, reason="superseded")
        self.assertIn("作废", modules_of(replaced)[0]["text"]["content"])
        self.assertNotIn("选中", json.dumps(replaced, ensure_ascii=False))

        empty = render.vote_closed_card(GAMES, [0, 0, 0], winner_index=None, voters=0, reason="timeout")
        self.assertIn("没人投票", modules_of(empty)[0]["text"]["content"])

    def test_long_names_stay_inside_the_header_limit(self):
        long_game = {"appid": 9, "name": "超长名字" * 40}
        card = render.vote_closed_card([long_game, GAMES[0]], [2, 1], winner_index=0, voters=3, reason="quorum")
        self.assertLessEqual(len(modules_of(card)[0]["text"]["content"]), 100)

    def test_result_announcement_names_the_winner_and_the_played_command(self):
        text = render.vote_result_markdown(GAMES[1], 2, 3, tie=True)
        self.assertIn("《Beta Raft》 胜出", text)
        self.assertIn("2 票 / 3 人投票", text)
        self.assertIn("平票", text)
        self.assertIn("`玩过 202`", text)

    def test_vote_value_round_trip_rejects_foreign_values(self):
        self.assertEqual(render.decode_vote_value(render.encode_vote_value("abc", 101)), ("abc", 101))
        for value in ("123", "vote::101", "vote:abc:x", "vote:a:b:1", "link:abc:1", "", None):
            self.assertIsNone(render.decode_vote_value(value), value)


class ButtonClickParsingTest(unittest.TestCase):
    def test_parses_the_message_btn_click_event(self):
        click = kook_bot.parse_button_click(click_event("vote:abc:101", user_id="u7", channel_id="c9", msg_id="card-5"))
        self.assertEqual(
            click,
            {"msg_id": "card-5", "user_id": "u7", "value": "vote:abc:101", "channel_id": "c9", "is_bot": False},
        )
        self.assertTrue(kook_bot.parse_button_click(click_event("vote:abc:101", bot=True))["is_bot"])

    def test_other_events_and_broken_bodies_are_not_clicks(self):
        joined = click_event("x")
        joined["extra"] = {"type": "joined_channel", "body": {"user_id": "u1", "channel_id": "c1"}}
        chat = dict(click_event("x"), type=9)
        no_body = click_event("x")
        no_body["extra"]["body"] = None
        no_value = click_event("")
        no_user = click_event("vote:abc:101", user_id="")
        no_user["extra"]["body"]["user_info"] = {}
        for event in (joined, chat, no_body, no_value, no_user, {}, None):
            self.assertIsNone(kook_bot.parse_button_click(event))


class TallyTest(unittest.TestCase):
    IDS = [101, 202, 303]

    def test_most_votes_wins(self):
        self.assertEqual(kook_bot.tally_votes(self.IDS, {"a": 202, "b": 202, "c": 101}), ([1, 2, 0], 1, False))

    def test_tie_goes_to_the_higher_ranked_game_and_is_flagged(self):
        self.assertEqual(kook_bot.tally_votes(self.IDS, {"a": 303, "b": 202}), ([0, 1, 1], 1, True))
        self.assertEqual(kook_bot.tally_votes(self.IDS, {"a": 303, "b": 101}), ([1, 0, 1], 0, True))

    def test_no_votes_means_no_winner_and_unknown_games_do_not_count(self):
        self.assertEqual(kook_bot.tally_votes(self.IDS, {}), ([0, 0, 0], None, False))
        self.assertEqual(kook_bot.tally_votes(self.IDS, {"a": 999}), ([0, 0, 0], None, False))

    def test_one_ballot_per_voter_with_changes_and_quorum(self):
        book = kook_bot.VoteBook()
        rnd = book.open("c1", "guild:g1", GAMES, now=100.0, seconds=180, quorum=2)
        self.assertEqual(rnd.cast("u1", 202), "new")
        self.assertEqual(rnd.cast("u1", 202), "same")
        self.assertEqual(rnd.cast("u1", 303), "changed")
        self.assertEqual(rnd.cast("u1", 999), "invalid")
        self.assertFalse(rnd.quorum_reached(), "one person changing their vote is still one voter")
        self.assertEqual(rnd.cast("u2", 303), "new")
        self.assertTrue(rnd.quorum_reached())

        closed = book.finish(rnd.vote_id, "quorum", 130.0)
        self.assertIs(closed, rnd)
        self.assertEqual((rnd.result.counts, rnd.result.winner_index, rnd.result.voters), ([0, 0, 2], 2, 2))
        self.assertEqual(rnd.cast("u3", 101), "closed")
        self.assertIsNone(book.finish(rnd.vote_id, "timeout", 140.0), "a vote closes once")
        self.assertIsNone(book.current("c1"))
        entry = rnd.log_entry()
        self.assertEqual((entry["winner"], entry["counts"], entry["reason"]), (303, [0, 0, 2], "quorum"))

    def test_superseded_vote_keeps_its_counts_but_has_no_winner(self):
        book = kook_bot.VoteBook()
        old = book.open("c1", "guild:g1", GAMES, now=0.0, seconds=180, quorum=4)
        old.cast("u1", 101)
        new = book.open("c1", "guild:g1", GAMES[:2], now=5.0, seconds=180, quorum=4)
        self.assertIs(book.current("c1"), new)
        book.finish(old.vote_id, "superseded", 6.0)
        self.assertIs(book.current("c1"), new, "closing the old vote leaves the new one in place")
        self.assertIsNone(old.winner())
        self.assertEqual(old.log_entry()["counts"], [1, 0, 0])
        self.assertIsNone(old.log_entry()["winner"])


class PickedRecordTest(unittest.TestCase):
    def test_vote_result_becomes_a_picked_record_and_a_vote_log_entry(self):
        state = state_store.normalize_state({})
        out = state_store.apply_vote_result(state, "guild:g1", vote_entry(), winner_name="Beta Raft")
        self.assertEqual(out, {"logged": True, "picked": 202})
        bucket = state["scopes"]["guild:g1"]
        [record] = bucket["records"]
        self.assertEqual(record["status"], "picked")
        self.assertEqual(record["name"], "Beta Raft")
        self.assertEqual((record["rank"], record["votes"], record["voters"], record["candidates"]), (2, 2, 3, 3))
        [logged] = bucket["vote_log"]
        self.assertEqual((logged["winner"], logged["rank"], logged["counts"]), (202, 2, [1, 2, 0]))

        # Round-trips through normalization (what every load and cloud push does).
        again = state_store.normalize_state(json.loads(json.dumps(state)))
        self.assertEqual(again["scopes"]["guild:g1"]["records"], [record])
        self.assertEqual(again["scopes"]["guild:g1"]["vote_log"], [logged])

    def test_picked_does_not_exclude_but_played_and_avoided_still_do(self):
        state = state_store.normalize_state(
            {
                "scopes": {
                    "guild:g1": {
                        "records": [
                            {"appid": 101, "status": "played", "name": "Alpha Party", "updated_at": 1},
                            {"appid": 303, "status": "avoided", "name": "Gamma Golf", "updated_at": 2},
                            {"appid": 404, "status": "wishlist", "name": "Delta", "updated_at": 3},
                        ]
                    }
                }
            }
        )
        state_store.apply_vote_result(state, "guild:g1", vote_entry(), winner_name="Beta Raft")
        self.assertEqual(server._excluded(state, scope="guild:g1"), {101, 303})

    def test_a_pick_never_overwrites_played_or_avoided(self):
        state = state_store.normalize_state(
            {"scopes": {"guild:g1": {"records": [{"appid": 202, "status": "played", "name": "Beta Raft", "updated_at": 1}]}}}
        )
        out = state_store.apply_vote_result(state, "guild:g1", vote_entry(), winner_name="Beta Raft")
        self.assertEqual(out, {"logged": True, "picked": None, "kept_status": "played"})
        self.assertEqual([r["status"] for r in state["scopes"]["guild:g1"]["records"]], ["played"])
        self.assertEqual(len(state["scopes"]["guild:g1"]["vote_log"]), 1, "the vote itself is still logged")

    def test_a_pick_replaces_a_wishlist_entry_and_clears_its_tombstone(self):
        state = state_store.normalize_state(
            {
                "scopes": {
                    "guild:g1": {
                        "records": [{"appid": 202, "status": "wishlist", "name": "Beta Raft", "updated_at": 1}],
                        "deleted": {"202": 500.0},
                    }
                }
            }
        )
        state_store.apply_vote_result(state, "guild:g1", vote_entry(at=1000.0))
        bucket = state["scopes"]["guild:g1"]
        self.assertEqual([(r["appid"], r["status"], r["name"]) for r in bucket["records"]], [(202, "picked", "Beta Raft")])
        self.assertNotIn("202", bucket["deleted"])

    def test_a_vote_without_winner_is_only_logged(self):
        state = state_store.normalize_state({})
        out = state_store.apply_vote_result(state, "guild:g1", vote_entry(winner=None, counts=(0, 0, 0), voters=0, reason="timeout"))
        self.assertEqual(out, {"logged": True, "picked": None})
        bucket = state["scopes"]["guild:g1"]
        self.assertEqual(bucket["records"], [])
        self.assertEqual((bucket["vote_log"][0]["winner"], bucket["vote_log"][0]["rank"]), (None, None))

    def test_merge_keeps_picks_and_unions_vote_logs(self):
        remote = {"scopes": {"guild:g1": {"records": [], "vote_log": [vote_entry(vote_id="v1", at=10.0)]}}}
        local = state_store.normalize_state({})
        state_store.apply_vote_result(local, "guild:g1", vote_entry(vote_id="v1", at=10.0))
        state_store.apply_vote_result(local, "guild:g1", vote_entry(vote_id="v2", at=20.0, winner=101, counts=(2, 0, 0), voters=2))
        local["scopes"]["guild:g1"]["vote_log"].append({"id": "", "at": "junk"})  # dropped by cleaning

        merged = state_store.merge_state_payloads(remote, local)
        bucket = merged["scopes"]["guild:g1"]
        self.assertEqual([v["id"] for v in bucket["vote_log"]], ["v1", "v2"])
        self.assertEqual({r["appid"]: r["status"] for r in bucket["records"]}, {101: "picked", 202: "picked"})

    def test_vote_log_keeps_only_the_newest_entries(self):
        state = state_store.normalize_state({})
        for i in range(5):
            state_store.apply_vote_result(state, "guild:g1", vote_entry(vote_id=f"v{i}", at=float(i)), limit=3)
        self.assertEqual([v["id"] for v in state["scopes"]["guild:g1"]["vote_log"]], ["v2", "v3", "v4"])

    def test_record_vote_result_persists_to_the_play_log_file(self):
        with temp_play_log() as path:
            out = server.record_vote_result(vote_entry(), "guild:g1", "Beta Raft")
            self.assertEqual(out["picked"], 202)
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["scopes"]["guild:g1"]["vote_log"][0]["id"], "v1")
            records = server.list_play_log(scope="guild:g1")["records"]
            self.assertEqual([(r["appid"], r["status"]) for r in records], [(202, "picked")])
            self.assertNotIn(202, server._excluded(server._load_log(), scope="guild:g1"))
            self.assertEqual(server.list_play_log(scope="guild:other")["records"], [], "picks stay in their own group")


def _rec_result(games, md="**🎮 今晚玩什么 · 筛选结果**"):
    return {"status": "ok", "markdown_preview": md, "recommended": [dict(g) for g in games]}


class SessionVoteOfferTest(unittest.TestCase):
    def test_a_recommendation_reply_offers_a_vote_on_the_listed_games(self):
        session = kook_bot.KookBotSession(cooldown_sec=0.0)
        with mock.patch.object(server, "recommend_coop_games", return_value=_rec_result(GAMES)):
            reply, offer = session.handle_message_with_vote("c1", "@What to play 2人 不恐怖", True, "guild:g1")
        self.assertIn("筛选结果", reply)
        self.assertEqual(offer["candidates"], GAMES)
        self.assertEqual((offer["scope"], offer["action"], offer["party_size"]), ("guild:g1", "recommend", 2))
        self.assertEqual(offer["query"]["horror"], "none")
        self.assertEqual(session.vote_offers, {}, "the offer is handed over once")

    def test_reroll_and_feedback_reroll_offer_the_new_list(self):
        session = kook_bot.KookBotSession(cooldown_sec=0.0)
        second = [{"appid": 404, "name": "Delta"}, {"appid": 505, "name": "Echo"}]
        third = [{"appid": 606, "name": "Foxtrot"}, {"appid": 707, "name": "Golf"}]
        with (
            mock.patch.object(server, "recommend_coop_games", side_effect=[_rec_result(GAMES), _rec_result(second), _rec_result(third)]),
            mock.patch.object(server, "log_play", return_value={"name": "Delta"}),
        ):
            session.handle_message_with_vote("c1", "@What to play 4人 不恐怖", True, "guild:g1")
            _, offer = session.handle_message_with_vote("c1", "换一批", False, "guild:g1")
            self.assertEqual([g["appid"] for g in offer["candidates"]], [404, 505])
            _, offer = session.handle_message_with_vote("c1", "第1个不好玩，推荐点别的", False, "guild:g1")
            self.assertEqual([g["appid"] for g in offer["candidates"]], [606, 707])

    def test_replies_without_a_new_list_offer_nothing(self):
        session = kook_bot.KookBotSession(cooldown_sec=0.0)
        self.assertIsNone(session.handle_message_with_vote("c1", "@What to play 今晚玩啥", True, "guild:g1")[1])
        card = {"status": "ok", "appid": 101, "name": "Alpha Party", "stars": "⭐", "review_tier": "好评", "positive_pct": 90}
        with mock.patch.object(server, "get_game_card", return_value=card):
            reply, offer = session.handle_message_with_vote("c1", "@What to play 详情 101", True, "guild:g1")
        self.assertIn("Alpha Party", reply)
        self.assertIsNone(offer)
        with mock.patch.object(server, "recommend_coop_games", return_value=_rec_result(GAMES[:1])):
            self.assertIsNone(session.handle_message_with_vote("c2", "@What to play 4人 恐怖", True, "guild:g1")[1], "nothing to vote on")

    def test_offer_from_the_real_snapshot_matches_the_numbered_list(self):
        session = kook_bot.KookBotSession(cooldown_sec=0.0)
        with bundled_snapshot_copy(), mock.patch.object(kook_bot, "call_llm_for_params", return_value=None):
            reply, offer = session.handle_message_with_vote("c1", "@What to play 4人 都行 价格无所谓", True, "guild:g1")
        self.assertIsNotNone(offer, reply)
        self.assertGreaterEqual(len(offer["candidates"]), 2)
        positions = [reply.index(f"**{i}. {render.fmt_title(g['name'])}**") for i, g in enumerate(offer["candidates"], 1)]
        self.assertEqual(positions, sorted(positions), "card buttons follow the list's numbering")

    def test_already_recorded_shows_picks_and_bare_undo_skips_them(self):
        session = kook_bot.KookBotSession(cooldown_sec=0.0)
        with temp_play_log():
            server.log_play(101, "avoided", scope="guild:g1", name="Alpha Party")
            server.record_vote_result(vote_entry(at=time.time() + 5), "guild:g1", "Beta Raft")

            listing = session.handle_message("c1", "@What to play 已记录", True, "guild:g1")
            self.assertIn("🎯 群投票选中  **《Beta Raft》**", listing)
            self.assertIn("🚫 不感兴趣  **《Alpha Party》**", listing)

            undo = session.handle_message("c1", "@What to play 撤销", True, "guild:g1")
            self.assertIn("Alpha Party", undo, "a bare 撤销 undoes the latest feedback, not the newer vote pick")
            self.assertIn("撤销 <AppID>", session.handle_message("c1", "@What to play 撤销", True, "guild:g1"))

            undo_pick = session.handle_message("c1", "@What to play 撤销 202", True, "guild:g1")
            self.assertIn("群投票选中记录", undo_pick)
            self.assertEqual(server.list_play_log(scope="guild:g1")["records"], [])


class VoteCoordinatorTest(unittest.TestCase):
    def run_async(self, coro):
        return asyncio.run(coro)

    def test_quorum_closes_the_vote_announces_and_records_the_pick(self):
        async def scenario():
            kook = FakeKook()
            votes = kook_bot.VoteCoordinator(kook, seconds=60, quorum=0)
            with mock.patch.object(server, "record_vote_result", return_value={"logged": True}) as record:
                rnd = await votes.start("c1", OFFER)
                [card_post] = kook.find("message/create", type=10)
                self.assertEqual(card_post["target_id"], "c1")
                card = json.loads(card_post["content"])
                values = [m["accessory"]["value"] for m in modules_of(card) if m["type"] == "section"]

                def click(value, user):
                    return kook_bot.parse_button_click(click_event(value, user_id=user, msg_id=rnd.msg_id))

                self.assertEqual(await votes.handle_click(click(values[1], "u1")), "new")
                self.assertEqual(await votes.handle_click(click(values[2], "u1")), "changed")
                self.assertEqual(await votes.handle_click(click(values[2], "u2")), "quorum")  # party of 2
                self.assertEqual(await votes.handle_click(click(values[0], "u3")), "stale")
                await votes.shutdown()
            return kook, rnd, record

        kook, rnd, record = self.run_async(scenario())
        acks = kook.find("message/create", temp_target_id="u1")
        self.assertEqual(len(acks), 2)
        self.assertIn("你投给了 《Beta Raft》（1/2 人已投）", acks[0]["content"])
        self.assertIn("已改投 《Gamma Golf》", acks[1]["content"])
        self.assertEqual(kook.find("message/create", temp_target_id="u3")[0]["content"], kook_bot.VOTE_STALE_TEXT)

        [update] = kook.find("message/update", msg_id=rnd.msg_id)
        closed = json.loads(update["content"])
        self.assertFalse(any("accessory" in m for m in modules_of(closed)))
        self.assertIn("Gamma Golf", modules_of(closed)[0]["text"]["content"])

        [announcement] = kook.find("message/create", type=9, quote=rnd.msg_id)
        self.assertIn("《Gamma Golf》 胜出", announcement["content"])
        self.assertIn("2 票 / 2 人投票", announcement["content"])

        record.assert_called_once()
        entry, scope, winner_name = record.call_args.args
        self.assertEqual((scope, winner_name), ("guild:g1", "Gamma Golf"))
        self.assertEqual((entry["winner"], entry["counts"], entry["voters"], entry["reason"]), (303, [0, 0, 2], 2, "quorum"))
        self.assertEqual(entry["query"]["players"], 2)

    def test_timeout_without_votes_updates_the_card_and_logs_no_pick(self):
        async def scenario():
            kook = FakeKook()
            votes = kook_bot.VoteCoordinator(kook, seconds=0.05, quorum=0)
            with mock.patch.object(server, "record_vote_result", return_value={"logged": True}) as record:
                rnd = await votes.start("c1", OFFER)
                await asyncio.sleep(0.3)
                await votes.shutdown()
            return kook, rnd, record

        kook, rnd, record = self.run_async(scenario())
        [update] = kook.find("message/update", msg_id=rnd.msg_id)
        self.assertIn("没人投票", update["content"])
        self.assertEqual(kook.find("message/create", type=9), [], "no announcement without a winner")
        entry = record.call_args.args[0]
        self.assertEqual((entry["winner"], entry["reason"], entry["voters"]), (None, "timeout", 0))

    def test_a_rejected_card_leaves_the_text_reply_alone(self):
        async def scenario():
            kook = FakeKook(reject_cards=True)
            votes = kook_bot.VoteCoordinator(kook, seconds=60, quorum=0)
            with mock.patch.object(server, "record_vote_result") as record:
                rnd = await votes.start("c1", OFFER)
                await votes.shutdown()
            return kook, votes, rnd, record

        kook, votes, rnd, record = self.run_async(scenario())
        self.assertIsNone(rnd)
        self.assertEqual(votes.book.rounds, {}, "no vote stays open without its card")
        self.assertEqual(len(kook.posts), 1, "one card attempt, no retry, no update")
        record.assert_not_called()

    def test_a_new_list_supersedes_the_open_vote(self):
        async def scenario():
            kook = FakeKook()
            votes = kook_bot.VoteCoordinator(kook, seconds=60, quorum=0)
            with mock.patch.object(server, "record_vote_result", return_value={"logged": True}) as record:
                first = await votes.start("c1", OFFER)
                first.cast("u1", 101)
                second = await votes.start("c1", dict(OFFER, candidates=GAMES[1:]))
                await asyncio.sleep(0.05)
                self.assertIs(votes.book.current("c1"), second)
                await votes.shutdown()
            return kook, first, record

        kook, first, record = self.run_async(scenario())
        [update] = kook.find("message/update", msg_id=first.msg_id)
        self.assertIn("作废", update["content"])
        entry = record.call_args.args[0]
        self.assertEqual((entry["id"], entry["reason"], entry["winner"], entry["counts"]), (first.vote_id, "superseded", None, [1, 0, 0]))

    def test_no_vote_when_disabled_too_few_games_or_the_run_is_about_to_hand_over(self):
        async def scenario():
            kook = FakeKook()
            off = kook_bot.VoteCoordinator(kook, seconds=0)
            near_end = kook_bot.VoteCoordinator(kook, seconds=180, runtime_deadline=time.time() + 60)
            normal = kook_bot.VoteCoordinator(kook, seconds=180)
            results = [
                await off.start("c1", OFFER),
                await near_end.start("c1", OFFER),
                await normal.start("c1", dict(OFFER, candidates=GAMES[:1])),
            ]
            return kook, results

        kook, results = self.run_async(scenario())
        self.assertEqual(results, [None, None, None])
        self.assertEqual(kook.posts, [])

    def test_bot_clicks_and_foreign_buttons_are_ignored(self):
        async def scenario():
            kook = FakeKook()
            votes = kook_bot.VoteCoordinator(kook, seconds=60)
            rnd = await votes.start("c1", OFFER)
            value = render.encode_vote_value(rnd.vote_id, 101)
            outcomes = [
                await votes.handle_click(kook_bot.parse_button_click(click_event(value, bot=True))),
                await votes.handle_click(kook_bot.parse_button_click(click_event("https://example.com"))),
            ]
            ballots = dict(rnd.ballots)
            await votes.shutdown()
            return outcomes, ballots

        outcomes, ballots = self.run_async(scenario())
        self.assertEqual(outcomes, ["ignored", "ignored"])
        self.assertEqual(ballots, {})

    def test_vote_settings_come_from_the_environment(self):
        cases = [
            ({}, (180.0, 0)),
            ({"KOOK_VOTE_SECONDS": "", "KOOK_VOTE_QUORUM": ""}, (180.0, 0)),
            ({"KOOK_VOTE_SECONDS": "45", "KOOK_VOTE_QUORUM": "3"}, (45.0, 3)),
            ({"KOOK_VOTE_SECONDS": "0"}, (0.0, 0)),
            ({"KOOK_VOTE_SECONDS": "abc", "KOOK_VOTE_QUORUM": "-2"}, (180.0, 0)),
            ({"KOOK_VOTE_SECONDS": "nan", "KOOK_VOTE_QUORUM": "inf"}, (180.0, 0)),
        ]
        for env, expected in cases:
            with mock.patch.dict(os.environ, env, clear=False):
                for key in ("KOOK_VOTE_SECONDS", "KOOK_VOTE_QUORUM"):
                    if key not in env:
                        os.environ.pop(key, None)
                self.assertEqual(kook_bot.vote_settings(), expected, env)


class GatewayVoteFlowTest(unittest.TestCase):
    def test_channel_list_gets_a_card_dm_does_not_and_clicks_close_the_vote(self):
        now_ms = int(time.time() * 1000)
        posts: list[tuple[str, dict]] = []
        next_id = 0

        class FakeAsyncClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, params=None):
                if url.endswith("/user/me"):
                    return FakeResp({"code": 0, "data": {"id": "999", "username": "What to play"}})
                if url.endswith("/guild/list"):
                    return FakeResp({"code": 0, "data": {"items": [{"id": "g1"}]}})
                if url.endswith("/channel/list"):
                    return FakeResp({"code": 0, "data": {"items": [{"id": "c1", "type": 1}]}})
                if url.endswith("/gateway/index"):
                    return FakeResp({"code": 0, "data": {"url": "wss://fake.kook/ws"}})
                return FakeResp({"code": 0, "data": {"items": []}})

            async def post(self, url, json=None):
                nonlocal next_id
                next_id += 1
                posts.append((url.split("/api/v3/", 1)[-1], dict(json or {})))
                return FakeResp({"code": 0, "data": {"msg_id": f"m{next_id}"}})

        def card_values():
            cards = [p for u, p in posts if u == "message/create" and p.get("type") == 10]
            if not cards:
                return []
            return [m["accessory"]["value"] for m in modules_of(json.loads(cards[0]["content"])) if m["type"] == "section"]

        def message(msg_id, author, content, *, dm=False):
            return {
                "s": 0,
                "sn": 1,
                "d": {
                    "type": 9,
                    "channel_type": "PERSON" if dm else "GROUP",
                    "target_id": "999" if dm else "c1",
                    "author_id": author,
                    "content": content,
                    "msg_id": msg_id,
                    "msg_timestamp": now_ms,
                    "extra": {"author": {"bot": False}, "mention": [] if dm else ["999"], "guild_id": "" if dm else "g1"},
                },
            }

        def click(user, index):
            values = card_values()
            return {"s": 0, "sn": 2, "d": click_event(values[index], user_id=user, channel_id="c1")}

        script = [
            lambda: message("g-msg", "u1", "(met)999(met) 2人 不恐怖"),
            lambda: message("dm-msg", "u9", "2人 不恐怖", dm=True),
            lambda: {"s": 0, "sn": 3, "d": dict(click_event("x"), extra={"type": "joined_channel", "body": {}})},
            lambda: click("u1", 1),
            lambda: click("u2", 1),
        ]

        class FakeWS:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def send(self, data):
                return None

            async def recv(self):
                if script:
                    return json.dumps(script.pop(0)())
                await asyncio.sleep(0.1)
                raise asyncio.TimeoutError()

        import websockets

        with (
            mock.patch.object(httpx, "AsyncClient", FakeAsyncClient),
            mock.patch.object(websockets, "connect", lambda *a, **k: FakeWS()),
            mock.patch.object(kook_bot, "RETRY_BASE_DELAY", 0.01),
            mock.patch.object(kook_bot, "VOTE_HANDOVER_MARGIN", 0.0),
            mock.patch.dict(os.environ, {"KOOK_VOTE_SECONDS": "0.8", "KOOK_VOTE_QUORUM": ""}),
            mock.patch.object(server, "sync_cloud_user_log", return_value=False),
            mock.patch.object(server, "recommend_coop_games", return_value=_rec_result(GAMES)),
            mock.patch.object(server, "record_vote_result", return_value={"logged": True}) as record,
        ):
            asyncio.run(kook_bot.run_kook_ws("fake-token", max_runtime_seconds=1.5))

        cards = [(u, p) for u, p in posts if p.get("type") == 10]
        self.assertEqual([(u, p["target_id"]) for u, p in cards], [("message/create", "c1")], "one card, in the channel only")
        replies = [(u, p.get("quote")) for u, p in posts if p.get("type") == 9 and p.get("quote") in {"g-msg", "dm-msg"}]
        self.assertEqual(replies, [("message/create", "g-msg"), ("direct-message/create", "dm-msg")])
        card_index = posts.index(cards[0])
        reply_index = posts.index(next(x for x in posts if x[1].get("quote") == "g-msg"))
        self.assertLess(reply_index, card_index, "the card follows the text list")

        card_msg_id = f"m{card_index + 1}"
        self.assertEqual([p.get("temp_target_id") for u, p in posts if p.get("temp_target_id")], ["u1"])
        self.assertEqual([p["msg_id"] for u, p in posts if u == "message/update"], [card_msg_id])
        [announcement] = [p for u, p in posts if p.get("quote") == card_msg_id]
        self.assertIn("《Beta Raft》 胜出", announcement["content"])

        record.assert_called_once()
        entry, scope, _ = record.call_args.args
        self.assertEqual((scope, entry["winner"], entry["reason"]), ("guild:g1", 202, "quorum"))


if __name__ == "__main__":
    unittest.main()
