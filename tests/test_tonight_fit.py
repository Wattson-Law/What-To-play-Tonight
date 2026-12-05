"""Tonight-fit ranking, community-review fallback, quote selection and the bot's hand-over catch-up."""
from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx

from coop_night_picker import db, engine, extractor, kook_bot, llm, render, server
from coop_night_picker.constants import CURATOR_SOURCES, REVIEW_TIERS
from scripts import build_snapshot

APPID = 4242420

# Hand-made community hub markup (same structure as steamcommunity.com/app/<id>/homecontent/).
COMMUNITY_HTML = f"""
<div class="apphub_Card modalContentLink interactable"
     data-modal-content-url="https://steamcommunity.com/profiles/76561190000000001/recommended/{APPID}/">
  <div class="apphub_CardContentMain"><div class="apphub_UserReviewCardContent">
    <div class="found_helpful">有 1,234 人觉得这篇评测有价值<br>有 56 人觉得这篇评测很欢乐</div>
    <div class="vote_header"><div class="reviewInfo">
      <div class="thumb"><img src="https://community.example/images/icon_thumbsUp.png?v=1"></div>
      <div class="title">推荐</div><div class="hours">总时数 12.5 小时</div>
    </div></div>
    <div class="apphub_CardTextContent"><div class="date_posted">发布于：2026 年 11 月 2 日</div>
      四个人联机互坑笑到肚子疼<br>强烈推荐和朋友一起玩！<br></div>
  </div></div>
</div>
<div class="apphub_Card modalContentLink interactable"
     data-modal-content-url="https://steamcommunity.com/id/grumpy/recommended/{APPID}/">
  <div class="apphub_CardContentMain"><div class="apphub_UserReviewCardContent">
    <div class="found_helpful">有 7 人觉得这篇评测有价值</div>
    <div class="vote_header"><div class="reviewInfo">
      <div class="thumb"><img src="https://community.example/images/icon_thumbsDown.png?v=1"></div>
      <div class="title">不推荐</div><div class="hours">总时数 0.9 小时</div>
    </div></div>
    <div class="apphub_CardTextContent"><div class="date_posted">发布于：2026 年 11 月 3 日</div>
      <div class="early_access_review">抢先体验版本评测</div><br>服务器老是掉线，房主一卡全队重来<br></div>
  </div></div>
</div>
<div class="apphub_Card" data-modal-content-url="https://steamcommunity.com/profiles/1/recommended/999999/">
  <div class="vote_header"><div class="thumb"><img src="icon_thumbsUp.png"></div></div>
  <div class="apphub_CardTextContent">别的游戏的评测</div>
</div>
<div class="apphub_Card"><div class="apphub_CardTextContent">没有链接的卡片</div></div>
"""


def _game(**overrides):
    game = {
        "appid": 1,
        "name": "G",
        "online_coop": 1,
        "is_free": 0,
        "price_cny": 68.0,
        "review_score": 8,
        "positive_pct": 90.0,
        "total_reviews": 2000,
        "horror_level": "none",
        "tags_json": [],
        "curators_json": [],
    }
    game.update(overrides)
    return game


class TonightFitEngineTest(unittest.TestCase):
    def test_quirky_coop_with_curators_beats_bigger_generic_title_in_same_tier(self):
        party = _game(
            appid=1,
            tags_json=["欢乐", "物理", "合作", "在线合作"],
            curators_json=["游饼", "UP鉴游组"],
            positive_pct=88.0,
            total_reviews=900,
            price_cny=28.0,
        )
        strategy = _game(appid=2, tags_json=["策略", "回合制策略", "4X", "多人"], positive_pct=91.0, total_reviews=80000)
        ranked = engine.rank([strategy, party], engine.Criteria.build(players=4))
        self.assertEqual([g["appid"] for g in ranked], [1, 2])
        self.assertIn("欢乐整活向", ranked[0]["fit_reasons"])
        self.assertIn("2位鉴赏家推荐", ranked[0]["fit_reasons"])

    def test_session_length_moves_long_survival_games(self):
        survival = _game(tags_json=["生存", "开放世界生存制作", "制作", "合作"])
        party = _game(tags_json=["派对游戏", "休闲", "合作"])

        def score(game, session):
            return engine.fit(game, engine.Criteria.build(session=session))[0]

        self.assertLess(score(survival, "short"), score(survival, None))
        self.assertGreater(score(survival, "long"), score(survival, None))
        self.assertGreater(score(party, "short"), score(party, None))
        self.assertIn("短局友好", engine.fit(party, engine.Criteria.build(session="short"))[1])
        self.assertIn("适合长线开荒", engine.fit(survival, engine.Criteria.build(session="long"))[1])

    def test_pvp_only_games_are_penalised_against_coop_ones(self):
        pvp = _game(tags_json=["玩家对战", "竞技", "射击"])
        mixed = _game(tags_json=["玩家对战", "合作", "射击"])
        criteria = engine.Criteria.build()
        diff = engine.fit(mixed, criteria)[0] - engine.fit(pvp, criteria)[0]
        self.assertAlmostEqual(diff, engine.W_COOP_CORE - engine.W_PVP_ONLY, places=2)

    def test_machine_feeds_are_not_counted_as_curators(self):
        game = _game(
            curators_json=["Steam物理互坑·欢乐联机热榜", "游饼"],
            feeds_json=["Steam热门愿望单·欢乐联机新游"],
        )
        self.assertEqual(engine.human_curators(game), ["游饼"])
        self.assertEqual(engine.human_curator_count(game), 1)
        self.assertEqual(
            set(engine.feed_hits(game)),
            {"Steam物理互坑·欢乐联机热榜", "Steam热门愿望单·欢乐联机新游"},
        )

    def test_normalize_session_accepts_any_wording(self):
        cases = {
            "short": "short",
            "短局（30-60分钟）": "short",
            "半小时": "short",
            "一两个小时": "medium",
            "medium": "medium",
            "不限时": "long",
            "通宵": "long",
            "": None,
            None: None,
            "随便聊聊": None,
        }
        for raw, expected in cases.items():
            self.assertEqual(engine.normalize_session(raw), expected, raw)

    def test_bayesian_quality_needs_volume(self):
        tiny = _game(positive_pct=100.0, total_reviews=3, review_score=0)
        proven = _game(positive_pct=95.0, total_reviews=5000, review_score=9)
        self.assertLess(engine.quality(tiny), engine.quality(proven))

    def test_remote_play_lets_one_copy_serve_the_group(self):
        any_budget, tight = engine.Criteria.build(), engine.Criteria.build(budget="under_50")
        pricey, pricey_shared = _game(price_cny=68.0), _game(price_cny=68.0, remote_play=1)
        score, reasons = engine.fit(pricey_shared, any_budget)
        self.assertAlmostEqual(score - engine.fit(pricey, any_budget)[0], engine.W_ONE_COPY)
        self.assertIn("一人买全员玩", reasons)
        self.assertNotIn("一人买全员玩", engine.fit(pricey, any_budget)[1])

        cheap, cheap_shared = _game(price_cny=38.0), _game(price_cny=38.0, remote_play=1)
        gain = engine.fit(cheap_shared, tight)[0] - engine.fit(cheap, tight)[0]
        self.assertAlmostEqual(gain, engine.W_ONE_COPY_TIGHT, msg="a tight budget makes the shared copy count more")
        free = _game(is_free=1, price_cny=0.0)
        self.assertLessEqual(engine.fit(cheap_shared, tight)[0], engine.fit(free, tight)[0], "never beats a free game")

    def test_remote_play_only_counts_when_someone_has_to_pay(self):
        free = _game(is_free=1, price_cny=0.0, remote_play=1)
        self.assertFalse(engine.one_copy_for_all(free))
        self.assertNotIn("一人买全员玩", engine.fit(free, engine.Criteria.build())[1])
        self.assertEqual(render.price_badge(free), "`免费`")
        # A free Demo already answers the cost question, so no extra points, but the badge still informs the group.
        demo = _game(has_demo=1, price_cny=68.0, remote_play=1)
        self.assertNotIn("一人买全员玩", engine.fit(demo, engine.Criteria.build())[1])
        self.assertEqual(render.price_badge(demo), "`¥68` `含Demo` `一人买全员玩`")
        self.assertFalse(engine.one_copy_for_all(_game(price_cny=None, remote_play=1)), "unknown price: nothing to buy yet")


class CommunityReviewTest(unittest.TestCase):
    def test_parse_community_reviews_extracts_cards_for_this_app_only(self):
        reviews = extractor.parse_community_reviews(COMMUNITY_HTML, APPID)
        self.assertEqual(len(reviews), 2)
        up, down = reviews
        self.assertTrue(up["voted_up"])
        self.assertEqual(up["votes_up"], 1234)
        self.assertEqual(up["votes_funny"], 56)
        self.assertEqual(up["author"]["playtime_at_review"], 750)
        self.assertEqual(up["review"], "四个人联机互坑笑到肚子疼\n强烈推荐和朋友一起玩！")
        self.assertEqual(up["recommendationid"], f"community:{APPID}:76561190000000001")
        self.assertFalse(down["voted_up"])
        self.assertEqual(down["votes_up"], 7)
        self.assertEqual(down["author"]["steamid"], "grumpy")
        self.assertEqual(down["review"], "服务器老是掉线，房主一卡全队重来")
        self.assertNotIn("发布于", up["review"] + down["review"])
        self.assertNotIn("抢先体验", down["review"])

    def test_quotes_from_community_reviews_are_verbatim_and_linked(self):
        reviews = extractor.parse_community_reviews(COMMUNITY_HTML, APPID)
        for review in reviews:
            for quote in extractor.extract_quotes(review, review["voted_up"], 3, appid=APPID):
                self.assertIn(quote["quote_text"], review["review"])
                self.assertEqual(quote["review_url"], review["review_url"])
        self.assertEqual(extractor.parse_community_reviews("", APPID), [])
        self.assertEqual(extractor.parse_community_reviews(None, APPID), [])

    def test_avoid_reasons_are_worded_for_people(self):
        reviews = extractor.parse_community_reviews(COMMUNITY_HTML, APPID)
        negatives = [r for r in reviews if not r["voted_up"]]
        self.assertEqual(extractor.build_avoid_reasons(negatives), ["掉线/网络问题(1条差评提及)"])

    def test_select_player_quotes_one_per_review_prefers_coop_and_skips_complaints(self):
        def review(rid, text, votes, url=None):
            return {
                "review": text,
                "voted_up": True,
                "votes_up": votes,
                "recommendationid": rid,
                "author": {"steamid": rid},
                "review_url": url or f"https://steamcommunity.com/id/{rid}/recommended/{APPID}/",
            }

        reviews = [
            review("a", "和朋友联机互坑太欢乐了。四人开黑节目效果拉满。可惜没人玩了，找不到队友。", 900),
            review("b", "可惜服务器老掉线，但联机还是挺欢乐。", 5000),
            review("c", "一晚上就通关了，流程很短。", 50),
            review("d", "和朋友一起玩很欢乐的派对游戏。", 10, url="https://store.steampowered.com/app/1/"),
            review("e", "和朋友开黑太好玩了他妈的。", 9999),
        ]
        picked = build_snapshot.select_player_quotes(reviews, True, 3, APPID)
        texts = [q["quote_text"] for q in picked]
        # one sentence per review, complaints and swearing lose, non-permalink URLs dropped
        self.assertEqual(len(texts), 3)
        self.assertTrue(texts[0].startswith(("和朋友联机互坑", "四人开黑")))
        self.assertNotIn("和朋友一起玩很欢乐的派对游戏", texts)
        self.assertFalse(any("他妈" in t for t in texts))
        self.assertEqual(texts[-1], "可惜服务器老掉线，但联机还是挺欢乐")


class BuildSnapshotCommunityFallbackTest(unittest.TestCase):
    def test_build_uses_community_reviews_when_appreviews_redirects(self):
        search_html = (
            f'<a class="search_result_row" data-ds-appid="{APPID}" data-ds-tagids="[3843,4136]">'
            '<span class="title">Fart Party</span></a>'
        )
        curator_html = (
            '<div class="recommendation">'
            f'<a data-ds-appid="{APPID}" data-ds-tagids="[3843]"><img src="" alt="Fart Party"></a>'
            '<span class="color_recommended">推荐</span>'
            '<div class="recommendation_desc">四人联机互坑，节目效果拉满。</div></div>'
        )
        store_html = (
            '<div data-featuretarget="appreviews" data-props="{&quot;summary_options&quot;:'
            '{&quot;summaryGlobalNoOutliers&quot;:{&quot;nReviews&quot;:1000,&quot;fRating&quot;:92.0,'
            '&quot;eReviewScore&quot;:9}}}"></div>'
        )

        class FakeClient:
            def __init__(self):
                self.community_pages = []

            def store_search(self, query, **params):
                return search_html

            def curator_recommendations(self, *args, **kwargs):
                return {"success": 1, "results_html": curator_html}

            def appdetails(self, appid):
                return {
                    str(appid): {
                        "success": True,
                        "data": {
                            "steam_appid": appid,
                            "name": "Fart Party",
                            "type": "game",
                            "is_free": True,
                            "short_description": "四人放屁互坑的物理派对游戏。",
                            "release_date": {"coming_soon": False, "date": "2025 年 3 月 1 日"},
                            "categories": [{"id": 38, "description": "在线合作"}],
                        },
                    }
                }

            def store_page(self, appid):
                return store_html

            def current_players(self, appid):
                return 0

            def community_followers(self, appid):
                return 0

            def app_news(self, appid, count=5):
                return []

            def appreviews(self, appid, review_type=None, playtime_filter_min=1):
                return {"ok": False, "unavailable": True}

            def community_reviews(self, appid, page=1, language="schinese"):
                self.community_pages.append((appid, page))
                return COMMUNITY_HTML if page == 1 else None

        fake = FakeClient()
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "games.sqlite"
            with (
                mock.patch.object(build_snapshot, "SteamClient", return_value=fake),
                mock.patch.object(build_snapshot, "translate_english_descriptions", return_value={}),
            ):
                build_snapshot.main(["--limit", "10", "--db", str(db_path), "--with-reviews"])

            conn = db.init_db(db_path)
            game = db.get_game(conn, APPID)
            quotes = db.get_quotes(conn, APPID)
            meta = db.get_snapshot_meta(conn)
            conn.close()

        self.assertEqual(fake.community_pages, [(APPID, 1)], "review tier 9 needs one page only")
        player = [q for q in quotes if str(q["recommendation_id"]).startswith("community:")]
        self.assertEqual({q["voted_up"] for q in player}, {0, 1})
        for q in player:
            self.assertRegex(q["review_url"], r"^https://steamcommunity\.com/(profiles|id)/[^/]+/recommended/\d+/")
        self.assertEqual(game["avoid_reasons_json"], ["掉线/网络问题(1条差评提及)"])
        self.assertTrue(game["updated_at"])
        # human curators and machine feeds are stored apart
        self.assertEqual(set(game["curators_json"]), {c["name"] for c in CURATOR_SOURCES})
        self.assertEqual(game["curator_count"], len(CURATOR_SOURCES))
        self.assertTrue(game["feeds_json"])
        self.assertTrue(all(name.startswith("Steam") for name in game["feeds_json"]))
        self.assertEqual(meta["review_source"], "community")
        self.assertEqual(meta["player_quotes"], str(len(player)))
        self.assertEqual(meta["games"], "1")
        self.assertTrue(meta["built_at"])

    def test_community_fallback_has_its_own_circuit_breaker(self):
        search_html = "".join(
            f'<a class="search_result_row" data-ds-appid="{820000 + i}" data-ds-tagids="[3843]">'
            f'<span class="title">Coop {i}</span></a>'
            for i in range(8)
        )
        store_html = (
            '<div data-featuretarget="appreviews" data-props="{&quot;summary_options&quot;:'
            '{&quot;summaryGlobalNoOutliers&quot;:{&quot;nReviews&quot;:300,&quot;fRating&quot;:85.0,'
            '&quot;eReviewScore&quot;:8}}}"></div>'
        )

        class BlockedClient:
            def __init__(self):
                self.community_calls = 0

            def store_search(self, query, **params):
                return search_html

            def curator_recommendations(self, *args, **kwargs):
                return {"success": 1, "results_html": ""}

            def appdetails(self, appid):
                return {
                    str(appid): {
                        "success": True,
                        "data": {
                            "steam_appid": appid,
                            "name": f"Coop {appid}",
                            "type": "game",
                            "is_free": True,
                            "short_description": "四人合作闯关。",
                            "release_date": {"coming_soon": False},
                            "categories": [{"id": 38, "description": "在线合作"}],
                        },
                    }
                }

            def store_page(self, appid):
                return store_html

            def current_players(self, appid):
                return 0

            def community_followers(self, appid):
                return 0

            def app_news(self, appid, count=5):
                return []

            def appreviews(self, appid, review_type=None, playtime_filter_min=1):
                return {"ok": False, "unavailable": True}

            def community_reviews(self, appid, page=1, language="schinese"):
                self.community_calls += 1
                return None  # every request fails, e.g. Steam blocking the runner

        blocked = BlockedClient()
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(build_snapshot, "SteamClient", return_value=blocked),
                mock.patch.object(build_snapshot, "translate_english_descriptions", return_value={}),
            ):
                build_snapshot.main(["--limit", "10", "--db", str(Path(tmp) / "g.sqlite"), "--with-reviews"])
        self.assertEqual(blocked.community_calls, 5)

    def test_translation_batches_small_requests_and_reports_failures(self):
        items = [(i, f"Game {i}", "A chaotic co-op party game.") for i in range(1, 20)]
        calls = []

        def fake_chat(system, user, **kwargs):
            # The build can wait, so it retries busy (429) replies; the bot cannot.
            self.assertEqual((kwargs["retries"], kwargs["retry_wait"]), (3, 20.0))
            batch = json.loads(user)
            calls.append(len(batch))
            if len(calls) == 2:
                llm.last_error = "HTTP 429"
                return None
            return {str(row["appid"]): "四人合作的混乱派对游戏。" for row in batch} | {"999": "不该出现"}

        with (
            mock.patch.object(llm, "config", return_value={"api_key": "k", "base_url": "https://llm.example/v1", "model": "m"}),
            mock.patch.object(llm, "chat_json", side_effect=fake_chat),
        ):
            out = build_snapshot.translate_english_descriptions(items, max_items=40)
        self.assertEqual(calls, [8, 8, 3])
        self.assertEqual(sorted(out), list(range(1, 9)) + list(range(17, 20)))
        self.assertNotIn(999, out)


class RecommendationSurfaceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.db_path = root / "games.sqlite"
        c = db.init_db(self.db_path)
        db.upsert_game(
            c,
            {
                "appid": 10,
                "name": "Fart Party",
                "online_coop": 1,
                "price_cny": 28.0,
                "remote_play": 1,
                "max_players": 4,
                "review_score": 8,
                "review_tier_zh": REVIEW_TIERS[8]["zh"],
                "positive_pct": 88.0,
                "total_reviews": 900,
                "tags_json": ["欢乐", "物理", "合作", "派对游戏"],
                "curators_json": ["游饼", "UP鉴游组"],
                "feeds_json": ["Steam物理互坑·欢乐联机热榜"],
            },
        )
        db.upsert_game(
            c,
            {
                "appid": 11,
                "name": "Grand Strategy",
                "online_coop": 1,
                "price_cny": 98.0,
                "max_players": 8,
                "review_score": 8,
                "review_tier_zh": REVIEW_TIERS[8]["zh"],
                "positive_pct": 91.0,
                "total_reviews": 80000,
                "tags_json": ["策略", "回合制策略", "4X", "大战略"],
            },
        )
        db.upsert_game(
            c,
            {
                "appid": 12,
                "name": "Bad Netcode",
                "online_coop": 1,
                "is_free": 1,
                "is_avoid": 1,
                "review_score": 5,
                "review_tier_zh": REVIEW_TIERS[5]["zh"],
                "avoid_reasons_json": ["network(3条提及)"],
            },
        )
        db.insert_quote(
            c,
            {
                "appid": 10,
                "recommendation_id": "curator-1",
                "voted_up": 1,
                "votes_helpful": 999,
                "quote_text": "[鉴赏家·游饼] 放屁互坑笑死",
                "review_url": "https://store.steampowered.com/curator/1/",
            },
        )
        db.insert_quote(
            c,
            {
                "appid": 10,
                "recommendation_id": "community:10:1",
                "voted_up": 1,
                "votes_helpful": 120,
                "quote_text": "四个人联机互坑笑到肚子疼",
                "dimensions_json": ["coop_quality"],
                "review_url": "https://steamcommunity.com/profiles/1/recommended/10/",
            },
        )
        db.set_snapshot_meta(c, built_at="2026-12-03T20:00:00+00:00", review_source="community", player_quotes=1, games=3)
        c.close()
        self.patch = mock.patch.multiple(server, DB_PATH=self.db_path, USER_LOG_PATH=Path(self.tmp.name) / "log.json")
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_recommendation_uses_fit_ranking_session_and_snapshot_stamp(self):
        res = server.recommend_coop_games(
            horror="none", budget="any", players=4, session_duration="短局（30-60分钟）", confirmed=True
        )
        self.assertEqual(res["status"], "ok")
        self.assertEqual([g["appid"] for g in res["recommended"]][:2], [10, 11])
        self.assertEqual(res["meta"]["ranking"], "tonight_fit")
        self.assertEqual(res["meta"]["session_duration"], "short")
        self.assertTrue(res["meta"]["session_duration_applied"])
        self.assertEqual(res["meta"]["snapshot"]["review_source"], "community")
        self.assertEqual(res["recommended"][0]["curators"], ["游饼", "UP鉴游组"])
        self.assertEqual(res["recommended"][0]["curator_count"], 2)
        self.assertTrue(res["recommended"][0]["remote_play"])
        self.assertIn("一人买全员玩", res["recommended"][0]["fit_reasons"])
        self.assertFalse(res["recommended"][1]["remote_play"])
        md = res["markdown_preview"]
        self.assertIn("`¥28` `一人买全员玩`", md)
        self.assertIn("数据 12-04 更新", md)
        self.assertIn("四个人联机互坑笑到肚子疼", md, "player quote with a co-op angle is shown first")
        self.assertIn("掉线/网络问题(3条提及)", md)
        self.assertNotIn("network(", md)
        self.assertNotIn("Steam物理互坑", md)

    def test_game_card_shows_both_review_tracks(self):
        card = server.get_game_card(10)
        self.assertEqual(card["positive_quotes"][0]["quote_text"], "四个人联机互坑笑到肚子疼")
        self.assertEqual(card["feeds"], ["Steam物理互坑·欢乐联机热榜"])
        md = render.game_card_markdown(card)
        self.assertIn("> 💬 四个人联机互坑笑到肚子疼", md)
        self.assertIn("> 🏅 游饼：放屁互坑笑死", md)
        self.assertIn("🖥️ 支持 Steam 远程同乐：一人拥有即可，好友免费串流加入", md)
        self.assertIn("https://store.steampowered.com/app/10/", md)


class KookBotUpgradeTest(unittest.TestCase):
    def test_session_length_reaches_the_recommender(self):
        session = kook_bot.KookBotSession(cooldown_sec=0.0)
        ok = {"status": "ok", "markdown_preview": "**ok**"}
        with mock.patch.object(server, "recommend_coop_games", return_value=ok) as rec:
            self.assertEqual(session.handle_message("ch-a", "@What to play 4人 短局 不恐怖", is_mentioned=True), "**ok**")
        self.assertEqual(rec.call_args.kwargs["session_duration"], "short")

        with (
            mock.patch.object(
                kook_bot, "call_llm_for_params", return_value={"session_duration": "通宵", "players": "null", "horror": None}
            ),
            mock.patch.object(server, "recommend_coop_games", return_value=ok) as rec,
        ):
            self.assertEqual(session.handle_message("ch-b", "@What to play 周末想找个能一起肝很久的", is_mentioned=True), "**ok**")
        self.assertEqual(rec.call_args.kwargs["session_duration"], "long")
        self.assertEqual(rec.call_args.kwargs["players"], 4)

    def test_ask_prompt_offers_session_length(self):
        session = kook_bot.KookBotSession(cooldown_sec=0.0)
        reply = session.handle_message("ch-c", "@What to play 今晚玩啥", is_mentioned=True)
        self.assertIn("时长", reply)

    def test_call_llm_for_params_uses_shared_client(self):
        with mock.patch.object(llm, "chat_json", return_value={"players": 4}) as chat:
            self.assertEqual(kook_bot.call_llm_for_params("四个人玩点轻松的"), {"players": 4})
        self.assertIn("session_duration", chat.call_args.args[0])
        with mock.patch.object(llm, "chat_json", return_value=["not", "a", "dict"]):
            self.assertIsNone(kook_bot.call_llm_for_params("随便"))

    def test_startup_backlog_keeps_only_recent_unanswered_user_messages(self):
        now = time.time()

        def msg(mid, age, author="u1", bot=False, quote=None, mtype=9):
            item = {"id": mid, "type": mtype, "create_time": int((now - age) * 1000), "author": {"id": author, "bot": bot}}
            if quote:
                item["quote"] = {"id": quote}
            return item

        items = [
            msg("old", 1800),
            msg("answered", 240),
            msg("reply", 230, author="999", bot=True, quote="answered"),
            msg("system", 60, mtype=255),
            msg("other-bot", 50, author="555", bot=True),
            msg("fresh-2", 30),
            msg("fresh-1", 120),
        ]
        backlog = kook_bot.startup_backlog(items, "999", now=now, window_seconds=600)
        self.assertEqual([m["id"] for m in backlog], ["fresh-1", "fresh-2"])
        self.assertEqual(kook_bot.startup_backlog(items, "999", now=now, window_seconds=0), [])

    def test_run_kook_ws_answers_mentions_sent_during_the_restart_gap(self):
        posted: list[tuple[str, dict]] = []
        now_ms = int(time.time() * 1000)
        history = [
            {"id": "m-old", "type": 9, "create_time": now_ms - 1_800_000, "content": "(met)999(met) 今晚玩啥",
             "author": {"id": "u1"}, "mention": ["999"]},
            {"id": "m-answered", "type": 9, "create_time": now_ms - 240_000, "content": "(met)999(met) 今晚玩啥",
             "author": {"id": "u2"}, "mention": ["999"]},
            {"id": "m-bot", "type": 9, "create_time": now_ms - 230_000, "content": "🎮 ...",
             "author": {"id": "999", "bot": True}, "quote": {"id": "m-answered"}},
            {"id": "m-fresh", "type": 9, "create_time": now_ms - 120_000, "content": "(met)999(met) 今晚玩啥",
             "author": {"id": "u3"}, "mention": ["999"]},
        ]

        class FakeResp:
            def __init__(self, payload):
                self.status_code = 200
                self._payload = payload

            def json(self):
                return self._payload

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
                if url.endswith("/message/list"):
                    return FakeResp({"code": 0, "data": {"items": history}})
                if url.endswith("/gateway/index"):
                    return FakeResp({"code": 0, "data": {"url": "wss://fake.kook/ws"}})
                return FakeResp({"code": 0, "data": {}})

            async def post(self, url, json=None):
                posted.append((url, dict(json or {})))
                return FakeResp({"code": 0, "data": {}})

        class FakeWS:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def send(self, data):
                return None

            async def recv(self):
                await asyncio.sleep(0.1)
                raise asyncio.TimeoutError()

        import websockets

        with (
            mock.patch.object(httpx, "AsyncClient", FakeAsyncClient),
            mock.patch.object(websockets, "connect", lambda *a, **k: FakeWS()),
            mock.patch.object(kook_bot, "RETRY_BASE_DELAY", 0.01),
            mock.patch.object(server, "sync_cloud_user_log", return_value=False),
        ):
            asyncio.run(kook_bot.run_kook_ws("fake-token", max_runtime_seconds=0.4))

        self.assertEqual(len(posted), 1, posted)
        url, payload = posted[0]
        self.assertTrue(url.endswith("/message/create"))
        self.assertEqual(payload["target_id"], "c1")
        self.assertEqual(payload["quote"], "m-fresh")


if __name__ == "__main__":
    unittest.main()
