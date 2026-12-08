"""KMarkdown rendering shared by the MCP tools (``markdown_preview``) and the KOOK bot.

KOOK renders a Markdown subset: no ``#`` headings, but ``**bold**``, ``> quote``
lines, inline code and links work. The bot splits replies longer than ~1800
characters, so every block here stays compact.

The group-vote card at the end is a KOOK CardMessage (JSON, sent as message type 10),
built to https://developer.kookapp.cn/doc/cardmessage.
"""
from __future__ import annotations

import datetime
import re

from . import engine
from .constants import AVOID_DIMENSION_ZH, FEED_NAME_PREFIX, REVIEW_TIERS

HORROR_ZH = {"none": "不恐怖", "mild": "微恐", "scary": "恐怖", "any": "不限恐怖"}
BUDGET_ZH = {"free_or_demo": "免费/Demo", "under_50": "50元以内", "any_paid": "付费买断", "any": "不限预算"}
MODE_ZH = {"online": "在线合作", "local": "本地同屏", "any": "在线/本地"}
FEEDBACK_HINT = "💡 直接回 `第2个不好玩，推荐点别的` / `玩过 游戏名` / `换一批` 自动记云端并换新"
# fit_reasons worth repeating in the compact list (price and player count are already in the meta line)
_VIBE_REASONS = ("欢乐整活向", "短局友好", "适合长线开荒", "近期新作")
_BEIJING = datetime.timezone(datetime.timedelta(hours=8))


def fmt_title(name) -> str:
    n = str(name or "").strip()
    return n if (n.startswith("《") and "》" in n) else f"《{n}》"


def compact_url(url) -> str:
    """Drop Steam's verbose snr= tracking token so replies stay short."""
    u = str(url or "").strip()
    if "snr=" in u and "store.steampowered.com/app/" in u:
        u = re.sub(r"([?&])snr=[^&]+&?", r"\1", u).rstrip("?&")
    return u


def truncate(text, limit: int) -> str:
    clean = " ".join(str(text or "").split())
    if len(clean) <= limit:
        return clean
    cut = clean[:limit].rstrip(" ，,。.;；:：-")
    # Avoid chopping the middle of an ASCII word
    if (
        cut
        and cut[-1].isascii()
        and cut[-1].isalnum()
        and len(clean) > len(cut)
        and clean[len(cut)].isascii()
        and clean[len(cut)].isalnum()
    ):
        space = cut.rfind(" ")
        if space >= limit // 2:
            cut = cut[:space]
    return cut.rstrip(" ，,。.;；:：-") + "…"


def is_curator_quote(quote: dict) -> bool:
    return str(quote.get("quote_text") or "").startswith("[鉴赏家·")


def split_curator_quote(text: str) -> tuple[str, str]:
    """'[鉴赏家·游饼] 爆笑多人游戏' -> ('游饼', '爆笑多人游戏')."""
    end = text.find("]")
    if text.startswith("[鉴赏家·") and end > 5:
        return text[5:end], text[end + 1 :].strip()
    return "鉴赏家", text


def price_badge(game: dict) -> str:
    if game.get("is_free"):
        return "`免费`"
    if game.get("price_cny"):
        badge = f"`¥{float(game['price_cny']):g}`"
        if game.get("has_demo"):
            badge += " `含Demo`"
        if engine.one_copy_for_all(game):
            badge += " `一人买全员玩`"
        return badge
    if game.get("has_demo"):
        return "`免费Demo`"
    return "`待定`"


def avoid_reason_text(reasons) -> str:
    """Join avoid reasons, translating legacy dimension keys like 'network(3条提及)'."""
    if not isinstance(reasons, list):
        reasons = [reasons] if reasons else []
    out = []
    for r in reasons:
        text = str(r)
        for key, zh in AVOID_DIMENSION_ZH.items():
            if text.startswith(f"{key}("):
                text = zh + text[len(key) :]
        out.append(text)
    return "、".join(out)


def snapshot_stamp(built_at: str | None) -> str:
    """'2026-12-03T02:33:58+00:00' -> '数据 12-03 更新' (Beijing date); '' when unknown."""
    if not built_at:
        return ""
    try:
        moment = datetime.datetime.fromisoformat(str(built_at).replace("Z", "+00:00"))
    except ValueError:
        return ""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.timezone.utc)
    return f"数据 {moment.astimezone(_BEIJING):%m-%d} 更新"


def _footer(snapshot_built_at: str | None) -> str:
    stamp = snapshot_stamp(snapshot_built_at)
    return f"{FEEDBACK_HINT}（{stamp}）" if stamp else FEEDBACK_HINT


def _quote_line(quote: dict, fallback_url: str) -> str | None:
    text = str(quote.get("quote_text") or "").strip()
    if not text:
        return None
    url = compact_url(quote.get("review_url") or fallback_url)
    if is_curator_quote(quote):
        curator, body = split_curator_quote(text)
        return f"> 🏅 鉴赏家 **{curator}**：{truncate(body, 72)}（[查看评测]({url})）"
    return f"> 💬 玩家评：{truncate(text, 72)}（👍{quote.get('votes_helpful', 0)} · [原评]({url})）"


def recommendation_markdown(
    groups: dict,
    avoid: list,
    players,
    horror,
    budget,
    mode: str = "online",
    tag: str | None = None,
    *,
    session: str | None = None,
    snapshot_built_at: str | None = None,
) -> str:
    badges = [
        f"`{players}人`",
        f"`{HORROR_ZH.get(horror, horror)}`",
        f"`{BUDGET_ZH.get(budget, budget)}`",
        f"`{MODE_ZH.get(mode, mode)}`",
    ]
    if session in engine.SESSION_ZH:
        badges.append(f"`{engine.SESSION_ZH[session]}`")
    if tag:
        badges.append(f"`{tag}`")
    lines = [f"**🎮 今晚玩什么 · 筛选结果**  {' '.join(badges)}"]

    shown = 0
    current_tier = None
    for tier_score, g in engine.pick_display(groups):
        if tier_score != current_tier:
            lines.append("")
            if current_tier is not None:
                lines.append("---")
            if tier_score == 0:
                lines.append("**🧪 整活新品 & 免费试玩专区**")
            else:
                tier = REVIEW_TIERS[tier_score]
                lines.append(f"**{tier['stars']} {tier['zh']}**")
            current_tier = tier_score
        shown += 1

        quotes = g.get("quotes") or []
        quote = quotes[0] if quotes else None
        human = [c for c in (g.get("curators") or []) if not str(c).startswith(FEED_NAME_PREFIX)]

        meta = [price_badge(g)]
        if g.get("max_players"):
            meta.append(f"`最多{g['max_players']}人`")
        if tier_score > 0:
            pos_pct = f"{float(g.get('positive_pct') or 0):.1f}%"
            if g.get("schinese_pct") is not None:
                meta.append(f"好评 {pos_pct}（简中 {float(g['schinese_pct']):.1f}%）")
            elif g.get("total_reviews"):
                meta.append(f"好评 {pos_pct}（{g['total_reviews']}篇）")
            else:
                meta.append(f"好评 {pos_pct}")
        else:
            if g.get("current_players"):
                meta.append(f"当前在线 {g['current_players']} 人")
            if g.get("followers"):
                meta.append(f"关注 {g['followers']} 人")
            if g.get("release_age_days") is not None:
                meta.append(f"上线{g['release_age_days']}天")
        if human and quote is not None and not is_curator_quote(quote):
            meta.append(f"🏅{len(human)}位鉴赏家")
        vibes = [r for r in (g.get("fit_reasons") or []) if r in _VIBE_REASONS][:2]
        meta.extend(f"`{r}`" for r in vibes)

        lines.append("")
        lines.append(f"**{shown}. {fmt_title(g['name'])}**  {' · '.join(meta)}")

        desc = truncate(g.get("short_desc_zh") or g.get("short_desc"), 64)
        steam_url = f"https://store.steampowered.com/app/{g.get('demo_appid') or g['appid']}/"
        lines.append(f"{desc}  [商店页]({steam_url})" if desc else f"🔗 [前往 Steam]({steam_url})")

        rendered = _quote_line(quote, steam_url) if quote else None
        if rendered:
            lines.append(rendered)
        elif human:
            lines.append(f"🏅 鉴赏家推荐：{'、'.join(human[:3])}")

    lines.extend(["", "---", "**⚠️ 避雷榜**"])
    if avoid:
        for g in avoid[:3]:
            fallback_tier = REVIEW_TIERS.get(int(g.get("review_score") or 0), REVIEW_TIERS[0])["zh"]
            reason = avoid_reason_text(g.get("avoid_reasons") or [])
            lines.append(f"• **{fmt_title(g['name'])}** — {reason or fallback_tier}")
            for q in (g.get("negative_quotes") or [])[:1]:
                body = truncate(q.get("quote_text"), 75)
                if body:
                    lines.append(f"> 避雷证据（来自玩家评测）：{body}（[原评]({compact_url(q.get('review_url', ''))})）")
    else:
        lines.append("• 暂无")

    lines.extend(["", _footer(snapshot_built_at)])
    return "\n".join(lines)


def demo_radar_markdown(
    items: list[dict],
    max_age_days: int | None,
    horror: str,
    players: int | None,
    mode: str,
    tag: str | None = None,
    widened: bool = False,
    *,
    snapshot_built_at: str | None = None,
) -> str:
    badges = [
        f"`近{max_age_days}天`" if max_age_days and not widened else "`全周期潜力试玩`",
        f"`{MODE_ZH.get(mode, mode)}`",
    ]
    if players:
        badges.append(f"`{players}人`")
    if horror and horror != "any":
        badges.append(f"`{HORROR_ZH.get(horror, horror)}`")
    if tag:
        badges.append(f"`{tag}`")
    lines = [f"**🧪 潜力新 Demo 雷达**  {' '.join(badges)}"]
    if not items:
        lines.extend(["", "当前筛选条件下暂无新上架的高潜力 Demo，试试放宽人数或恐怖条件。"])
        return "\n".join(lines)
    for i, g in enumerate(items, 1):
        age = g.get("release_age_days")
        meta = [f"`上线{age}天`" if age is not None else "`热门试玩`"]
        if g.get("max_players"):
            meta.append(f"`最多{g['max_players']}人`")
        meta.append(f"潜力分 **{float(g.get('potential_score') or 0):.1f}**")
        lines.append("")
        lines.append(f"**{i}. {fmt_title(g['name'])}**  {' · '.join(meta)}")

        signals: list[str] = []
        ccu = int(g.get("current_players") or 0)
        fol = int(g.get("followers") or 0)
        d_ccu = int(g.get("delta_ccu") or 0)
        d_fol = int(g.get("delta_followers") or 0)
        news = int(g.get("recent_news_count") or 0)
        if ccu > 0:
            signals.append(f"在线 **{ccu}** 人" + (f"（↑+{d_ccu}）" if d_ccu >= 15 else ""))
        if fol > 0:
            if d_fol >= 10:
                signals.append(f"关注 **{fol}** 人（↑+{d_fol}/天）")
            elif fol * 7 >= 1000:
                signals.append(f"关注 **{fol}** 人（约 {fol * 7 / 1000:.1f}k–{fol * 12 / 1000:.1f}k 愿望单）")
            else:
                signals.append(f"关注 **{fol}** 人")
        if news > 0:
            signals.append(f"近14天更新 {news} 次")
        if g.get("has_schinese"):
            signals.append("简中")
        if g.get("has_trailer"):
            signals.append("含预告")
        if g.get("has_ai_disclosure"):
            signals.append("⚠️AI披露")
        if signals:
            lines.append(f"📈 {' · '.join(signals)}")

        steam_url = f"https://store.steampowered.com/app/{g.get('demo_appid') or g['appid']}/"
        desc = truncate(g.get("short_desc_zh") or g.get("short_desc"), 72)
        lines.append(f"{desc}  [去试玩]({steam_url})" if desc else f"🔗 [前往 Steam 试玩]({steam_url})")
    stamp = snapshot_stamp(snapshot_built_at)
    hint = "💡 直接回 `第2个不好玩，推荐点别的` / `换一批` 自动记录并换新"
    lines.extend(["", f"{hint}（{stamp}）" if stamp else hint])
    return "\n".join(lines)


def game_card_markdown(card: dict) -> str:
    """Evidence card for one game: both review tracks, curator backing and avoid reasons."""
    meta = [price_badge(card).replace("`免费Demo`", "`免费试玩Demo`")]
    if card.get("max_players"):
        meta.append(f"`最多{card['max_players']}人`")
    review_line = f"{card['stars']} {card['review_tier']}（好评 {float(card.get('positive_pct') or 0):.1f}%"
    if card.get("schinese_pct") is not None:
        review_line += f"｜简中 {float(card['schinese_pct']):.1f}%"
    review_line += "）"
    lines = [
        f"**🎮 {fmt_title(card['name'])}**  {' · '.join(meta)}  `AppID: {card['appid']}`",
        f"📊 {review_line}",
    ]
    if engine.one_copy_for_all(card):
        lines.append("🖥️ 支持 Steam 远程同乐：一人拥有即可，好友免费串流加入")
    early = []
    if card.get("current_players"):
        early.append(f"在线 **{card['current_players']}** 人")
    if card.get("followers"):
        early.append(f"关注 **{card['followers']}** 人")
    if early:
        lines.append(f"📈 {' · '.join(early)}")
    human = [c for c in (card.get("curators") or []) if not str(c).startswith(FEED_NAME_PREFIX)]
    if human:
        lines.append(f"🏅 鉴赏家推荐：{'、'.join(human[:4])}")
    desc = truncate(card.get("short_desc_zh") or card.get("short_desc"), 90)
    if desc:
        lines.append(desc)

    positives = card.get("positive_quotes") or []
    player_q = next((q for q in positives if not is_curator_quote(q)), None)
    curator_q = next((q for q in positives if is_curator_quote(q)), None)
    if player_q:
        lines.append(f"> 💬 {truncate(player_q.get('quote_text'), 110)}")
    if curator_q:
        curator, body = split_curator_quote(str(curator_q.get("quote_text") or ""))
        lines.append(f"> 🏅 {curator}：{truncate(body, 110)}")
    reasons = avoid_reason_text(card.get("avoid_reasons") or [])
    if reasons:
        lines.append(f"⚠️ 避雷：{reasons}")
    negatives = card.get("negative_quotes") or []
    if negatives:
        lines.append(f"> 👎 {truncate(negatives[0].get('quote_text'), 90)}")
    lines.append(f"🔗 [Steam 商店页](https://store.steampowered.com/app/{card['appid']}/)")
    return "\n".join(lines)


# --------------------------------------------------------------------------- KOOK group vote card
#
# CardMessage limits that matter here: a header holds plain text of at most 100 characters;
# a section's accessory button must sit on the right; a button with click "return-val" makes
# KOOK send the bot a message_btn_click event carrying the button's string value.

VOTE_VALUE_PREFIX = "vote"
_HEADER_LIMIT = 99  # truncate() may append "…", and a header allows 100 characters


def encode_vote_value(vote_id: str, appid: int) -> str:
    """The button value KOOK echoes back on click: ``vote:<vote_id>:<appid>``."""
    return f"{VOTE_VALUE_PREFIX}:{vote_id}:{int(appid)}"


def decode_vote_value(value) -> tuple[str, int] | None:
    """``(vote_id, appid)`` from a button value, or None when it is not one of our vote buttons."""
    parts = str(value or "").split(":")
    if len(parts) != 3 or parts[0] != VOTE_VALUE_PREFIX or not parts[1] or not parts[2].isdigit():
        return None
    return parts[1], int(parts[2])


def _vote_game_title(game: dict) -> str:
    return fmt_title(game.get("name") or f"AppID {game.get('appid')}")


def _header(text: str) -> dict:
    return {"type": "header", "text": {"type": "plain-text", "content": truncate(text, _HEADER_LIMIT)}}


def _context(text: str) -> dict:
    return {"type": "context", "elements": [{"type": "kmarkdown", "content": text}]}


def vote_card(vote_id: str, candidates: list[dict], *, closes_at: float, quorum: int) -> list[dict]:
    """Open vote: one return-val button per game, numbered like the recommendation list above it."""
    deadline = datetime.datetime.fromtimestamp(closes_at, _BEIJING).strftime("%H:%M")
    modules = [
        _header("🗳️ 今晚玩哪个？点按钮投票"),
        _context(f"每人一票，点别的可以改票 · {deadline} 截止，{quorum} 人投完提前开奖 · 商量好了也可以 @我 说「就玩第2个」"),
        {"type": "divider"},
    ]
    for i, game in enumerate(candidates, 1):
        modules.append(
            {
                "type": "section",
                "mode": "right",
                "text": {"type": "kmarkdown", "content": f"**{i}. {_vote_game_title(game)}**"},
                "accessory": {
                    "type": "button",
                    "theme": "primary",
                    "click": "return-val",
                    "value": encode_vote_value(vote_id, game["appid"]),
                    "text": {"type": "plain-text", "content": "投这个"},
                },
            }
        )
    return [{"type": "card", "theme": "info", "size": "lg", "modules": modules}]


def vote_closed_card(
    candidates: list[dict],
    counts: list[int],
    *,
    winner_index: int | None,
    voters: int,
    reason: str,
    tie: bool = False,
) -> list[dict]:
    """The same card once the vote is over: buttons gone, votes per game, the winner marked."""
    if reason == "superseded":
        title = "🗳️ 换了一批，这轮投票作废"
    elif winner_index is None:
        title = "🗳️ 投票结束 · 没人投票"
    elif reason == "declared":
        title = f"🗳️ 定了 · {_vote_game_title(candidates[winner_index])}"
    else:
        title = f"🗳️ 投票结束 · {_vote_game_title(candidates[winner_index])} 胜出"
    modules = [_header(title), {"type": "divider"}]
    for i, (game, count) in enumerate(zip(candidates, counts), 1):
        crown = "🏆 " if winner_index == i - 1 else ""
        modules.append(
            {"type": "section", "text": {"type": "kmarkdown", "content": f"{crown}**{i}. {_vote_game_title(game)}** · {count} 票"}}
        )
    note = f"共 {voters} 人投票"
    if winner_index is not None:
        note += " · 群里直接定的" if reason == "declared" else ("，平票按推荐顺序取靠前的" if tie else "")
        note += " · 已记为本群「选中」"
    elif reason != "superseded":
        note += " · 定了的话 @我 说「就玩第N个」，我记下来"
    modules.append(_context(note))
    theme = "success" if winner_index is not None else "secondary"
    return [{"type": "card", "theme": theme, "size": "lg", "modules": modules}]


def vote_result_markdown(game: dict, votes: int, voters: int, *, tie: bool = False) -> str:
    """Channel announcement for a vote that produced a winner."""
    head = f"🎉 **投票结果：{_vote_game_title(game)} 胜出**（{votes} 票 / {voters} 人投票）"
    if tie:
        head += "，平票按推荐顺序取靠前的"
    return (
        f"{head}\n"
        f"已记为本群「选中」，不影响以后的推荐。玩完了发 `玩过 {game['appid']}`，以后就不再推它。"
    )


def _pct(rate) -> str:
    return "—" if rate is None else f"{round(float(rate) * 100)}%"


def _num_text(value) -> str:
    if value is None:
        return "—"
    return f"{value:g}" if isinstance(value, float) else str(value)


def stats_markdown(stats: dict, *, title: str = "本群推荐统计") -> str:
    """KMarkdown for stats.compute(): pick rate, rerolls and which rank won, from the group votes."""
    days = stats.get("days")
    window = f"近 {days:g} 天" if days else "全部记录"
    head = f"📊 **{title}（{window}）**"
    if not stats.get("lists"):
        return f"{head}\n还没有群投票记录。推荐列表下面会出现投票卡，大家投完就有统计了。"
    triggers = stats.get("triggers") or {}
    lines = [
        head,
        f"• 开黑 {stats['nights']} 晚，{stats['nights_with_pick']} 晚定下了要玩的游戏（选中率 {_pct(stats.get('night_pick_rate'))}）",
        (
            f"• 推荐了 {stats['lists']} 批：新条件 {triggers.get('fresh', 0)} 批，换一批 {triggers.get('reroll', 0)} 次，"
            f"说不好玩后重推 {triggers.get('feedback', 0)} 次（平均每晚换 {_num_text(stats.get('rerolls_per_night'))} 次）"
        ),
    ]
    if triggers.get("unknown"):
        lines.append(f"  另有 {triggers['unknown']} 批是早期记录，没区分是不是换一批")
    picks = stats.get("picks") or 0
    if picks:
        declared = stats.get("declared_picks") or 0
        lines.append(
            f"• 选中 {picks} 次{f'（{declared} 次是群里直接说定的）' if declared else ''}："
            f"平均看 {_num_text(stats.get('lists_per_pick'))} 批才定下，"
            f"第一批就选中 {stats.get('first_list_picks', 0)} 次；每批的选中率 {_pct(stats.get('pick_rate'))}"
        )
        ranks = stats.get("rank_counts") or {}
        if ranks:
            rank_text = " · ".join(f"第{rank}名 {count} 次" for rank, count in ranks.items())
            lines.append(f"• 胜出名次：{rank_text}（榜首胜出 {_pct(stats.get('top1_share'))}）")
        top = []
        for item in stats.get("top_picks") or []:
            title_text = fmt_title(item.get("name") or f"AppID {item.get('appid')}")
            top.append(f"{title_text} {item.get('picks')} 次")
        if top:
            lines.append(f"• 最常选中：{'、'.join(top)}")
        lines.append(f"• 选中后标了玩过：{stats.get('picked_then_played', 0)}/{picks}")
    closed = sum(count for reason, count in (stats.get("reasons") or {}).items() if reason != "superseded")
    if closed:
        lines.append(
            f"• 投完的 {closed} 次里平均 {_num_text(stats.get('avg_voters'))} 人参与；"
            f"没人投 {stats.get('silent_votes', 0)} 次，平票 {stats.get('ties', 0)} 次"
        )
    return "\n".join(lines)
