# coop-night-picker（今晚玩什么）

“今晚玩什么”是一个把 **Steam 鉴赏家人工背书 + 真实玩家评测原话** 汇成离线快照，再通过 **MCP 工具** 和 **KOOK 群机器人** 两个入口输出「今晚开黑玩什么」的服务。

它不抓 Steam 搜索生数据（那会把一堆没评分的垃圾捞上来），而是**汇总别人的汇总**：头部中文鉴赏家的榜单与百字锐评、热门愿望单、新发售榜、Demo 榜，交叉命中后才进入候选池。

## 一、数据从哪来

| 来源 | 作用 | 实现 |
|---|---|---|
| 8 条 Friendslop 检索式 | 零人工干预捞“妖精搞笑”联机小游戏 | `constants.FRIENDSLOP_FEEDS`：常见公式 = `3843 在线合作` + (`4136 欢乐` / `1719 喜剧` / `3968 物理` / `7178 派对`)，外加 `filter=popularwishlist`、`sort_by=Released_DESC`、`category1=10&category3=38`（Demo 榜） |
| 3 条每日新 Demo 雷达 | 发现上线 1–7 天、尚未出评的“小而美”潜力 Demo | `constants.DEMO_RADAR_FEEDS`（`Released_DESC` 最新联机 Demo）+ 实时在线人数 `GetNumberOfCurrentPlayers` + 本体社区关注数 `memberslistxml` + 近 14 天开发日志 `GetNewsForApp` + 简中/预告片/AI 披露质感打分 |
| 8 位鉴赏家 | 人类买手背书 + 锐评原话 | `constants.CURATOR_SOURCES`：小黑盒盒娘后援会、中国鉴赏家同好会、游饼、中国玩家鉴赏组、UP鉴游组、好玩✔Fun、CowLevel.Net、Co-Optimus |
| Steam `appdetails` | 价格 / 分类 / 支持人数 / 简介 | `steam_client.get_appdetails`（官方站 → `steamstore-a.akamaihd.net` 回退，不跟 30x） |
| Steam 商店页 | 标签、全语言/简中好评率 | `extractor` 解析 `InitAppTagModal`、`data-featuretarget="appreviews"` |
| 玩家评测 | 玩家原话 + 避雷原因 | 先试 `/appreviews/` JSON；它现在对匿名请求一律 302 到商店首页，连续 3 次失败后熔断，改抓**社区中心评测页** `steamcommunity.com/app/<id>/homecontent/`（简中、按「最有价值」排序，褒贬不一及以下的游戏多抓一页差评）→ `extractor.parse_community_reviews` |

关键判定：
- **鉴赏家锐评含负面词**（阉割/赶工/快逃/半成品/骗钱…）→ 该条翻转为 `not_recommended`、`voted_up=0`，游戏被压到低档并进避雷榜。这是把《生化危机3》这类“大厂旧作”挤出推荐位的关键机制。
- **每条玩家引文必须是原始评测的真子串**（6–80 字），由 `extractor` 断言，`verify_snapshot.py` 复核；只收真实评测链接（`/profiles/…` 或 `/id/…/recommended/<appid>/`）。
- **引文挑选**（`build_snapshot.select_player_quotes`）：每篇评测只取一句，再跨评测排序；好评优先「联机/开黑/互坑」类句子，差评优先「掉线/劝退」类句子；好评里的抱怨句（缺少/可惜/退款…）排到最后，带脏话的句子不收。
- **鉴赏家 ≠ 机器榜单**：8 位人类鉴赏家写进 `curators_json` / `curator_count`；Friendslop 检索式命中写进 `feeds_json`，只作发现信号，不冒充“N 位鉴赏家推荐”。
- 避雷原因用中文写给人看：`掉线/网络问题(3条差评提及)`、`劝退槽点(…)`、`简中好评率偏低(…)`、`鉴赏家避雷(…)`。
- 鉴赏家锐评里的“每日福利游戏激活码”“求关注~”等自 promo 文案会被清洗掉。

### 推荐怎么排（今晚适配度）

档位分组不变（Steam 九档，≥3 档时每档最多 2 款、总共最多 6 款），**每档里谁上**由 `engine.fit` 的“今晚适配度”决定：

| 信号 | 作用 |
|---|---|
| 质量 | 好评率按评测量做贝叶斯收缩（先验 70%、权重 25 篇），3 篇 100% 不会压过 5000 篇 95% |
| 人类鉴赏家 | `4 × log2(1+人数)`；机器榜单命中只加 1 分/条，最多 3 |
| 整活 DNA | 前 10 个标签含 欢乐/喜剧/物理/派对 → +7（本项目的核心口味） |
| 合作 vs 纯对战 | 前 6 标签含合作 +2；前 8 标签全是对战竞技、没有合作 −6 |
| 人数 / 时长 | 支持人数够 +3；`短局` 偏好派对/休闲、压生存建造开放世界（±5），`不限时` 反之 |
| 价格 / 新鲜度 | 免费或可试玩 +2、50 元内 +1、90 天内新作 +2 |
| 一人买全员玩 | 付费游戏支持 Steam 远程同乐（只需房主拥有，好友免费串流加入）+0.5，预算选「50 元以内」时 +1；50 元内的这类游戏最多和免费游戏打平。价格旁显示 `一人买全员玩` |

筛选（恐怖/预算/人数/模式/标签）、配对去重（本体与 Demo 只出一个）、排序都只在 `engine.py` 一处实现，快照、实时回退、Demo 雷达共用。

## 二、云端流水线（GitHub Actions，零本地维护）

```
push / 每日 03:17 UTC（北京时间 11:17）/ 手动 Run workflow
   ↓  .github/workflows/update_snapshot.yml
build_snapshot.py --limit 180 --with-reviews →  data/games.sqlite（含 30 个潜力新 Demo 雷达名额）
verify_snapshot.py                           →  结构 / 档位 / 引文子串校验 + 玩家原话条数
git commit data/games.sqlite [skip ci]       →  main（先 pull --rebase -X theirs 再推）
```

快照约 180 款，7/7 目标妖精小游戏（逢考弊过、Dear Passengers、潜艇菜鸟团、Fart Together、PeeVPee、SCAM Line、青蛙小队）全部自动命中。

每次构建把「构建时间、游戏数、玩家原话条数、鉴赏家引文条数、评测来源、中文简介条数」写进快照的 `snapshot_meta` 表：推荐结果末尾会显示 `数据 MM-DD 更新`；`verify_snapshot.py` 会打印这些数字，玩家原话为 0 时在 Actions 运行摘要里打一条 `No player review quotes` 警告（不阻断提交）。

纯英文简介由 LLM 生成一句中文玩法简介（`short_desc_zh`），每批 8 款，失败原因直接打印在构建日志里。旧版一次塞 25 款，回复超过 token 上限被截断，JSON 解析失败，结果一条都没写进去。

Steam 的 `appdetails` 对不少 Demo 不给简介（2026-12-05 的快照里 51 个 Demo 有 13 个是空的），卡片上就没有介绍。这时构建会改用本体的简介，本体多半已经有中文；Demo 没写支持人数时，也用本体推断出的人数：人数未知的游戏按人数筛选时一律放行，双人游戏也会推给 4 个人，有了人数才能筛对，也能拿到「支持N人」的适配加分。

翻译要在仓库 **Settings → Secrets and variables → Actions** 里配一个 OpenAI 兼容服务：`LLM_API_KEY`、`LLM_BASE_URL`（服务商给的 OpenAI 兼容地址，带不带末尾的 `/chat/completions` 都行）、`LLM_MODEL`。推荐智谱的免费模型 GLM-4.7-Flash：`LLM_BASE_URL` 填 `https://open.bigmodel.cn/api/paas/v4`，`LLM_MODEL` 填 `glm-4.7-flash`，`LLM_API_KEY` 在 [智谱开放平台](https://bigmodel.cn/usercenter/proj-mgmt/apikeys) 创建（选“标准 API”的 key）。如果 Actions 连不上国内站，可以换国际站 `https://api.z.ai/api/paas/v4`，模型不变，key 要在 Z.ai 另建。GLM-4.7 起默认先“思考”再回答，会吃掉机器人解析只有 150 token 的输出额度，所以 `llm.py` 对这两个域名自动带上 `"thinking": {"type": "disabled"}`。免费模型忙的时候会回 HTTP 429（`1305 该模型当前访问量过大`），快照构建对每批最多重试 3 次（间隔 20、40、60 秒），仍没译成的留到下次构建；机器人要几秒内回复，不重试。没配时构建日志会写 `zh summaries: skipped N (no LLM configured ...)`，简介保持英文。译好的中文会跟着快照保留，英文原文不变就不再重译，所以每天只有新上榜的游戏需要调用。以前不配也能用的 GitHub Models 已于 2026-07-30 下线，现在那个地址对所有请求都只回一个 `OK`。

## 三、消费端 A：MCP 工具

`python -m coop_night_picker.server`（FastMCP）

- `recommend_coop_games(horror, budget, players, mode, session_duration, tag, confirmed, limit_per_tier)`：按 9 档评价分组、档内按今晚适配度排序 + 避雷榜（同样满足筛选条件、最容易踩的 3 款）+ Markdown 预览；`confirmed=false` 时返回一次性追问（人数/恐怖/预算/时长，自动过滤不可下载游玩的未发售游戏）。`session_duration` 接受 `short|medium|long`，也接受 `短局`、`一两个小时`、`通宵` 等原话；每款带 `fit_score` / `fit_reasons` / `remote_play`（是否支持 Steam 远程同乐），`meta.snapshot` 给出快照构建时间与评测来源。
- `discover_potential_demos(max_age_days, horror, players, mode, tag, min_score, limit)`：发现上线 1–14 天或试玩阶段的高潜力小而美 Demo，附实时在线人数、本体关注数、近 14 天更新次数与质感标记。
- `get_game_card(appid, include_quotes)`：全语言/简中双轨好评率、人类鉴赏家名单（`feeds` 单列机器榜单）、玩家原话 + 鉴赏家锐评两条证据线、差评原话、避雷原因。
- `resolve_game(query, limit)`：先本地 SQLite，不足再打 Steam 搜索。
- `log_play(appid, status, note)`：`played` / `avoided` / `wishlist`，前两者自动从后续推荐里排除。`list_play_log` 还会列出 KOOK 群投票产生的 `picked` 记录，它不参与排除。
- `recommendation_stats(scope, days)`：推荐质量统计（见下文「推荐统计」），`scope="*"` 汇总所有分组，`days=0` 统计全部保留的记录。
- `tonight_playbook`：提示词，约束客户端最多追问一轮。

运行时若本地没有 `data/games.sqlite`，会自动拉 `raw.githubusercontent.com/.../main/data/games.sqlite` 到临时目录（`COOP_NIGHT_PICKER_DISABLE_CLOUD=1` 可关）；两者都没有时才走实时鉴赏家抓取。

## 四、消费端 B：KOOK 机器人

`.github/workflows/kook_bot.yml` + `scripts/run_kook_bot.py`（WebSocket 网关 + REST 轮询双通道，避免漏消息）

- **在线策略（接力）**：push 拉起的那轮跑 5h17m（`KOOK_MAX_RUNTIME_SECONDS=19000`），接力和手动运行按 `runtime_hours` 跑，默认 5 小时（18000 秒），最多 5.28 小时。每轮交接都会重启机器人（忘掉刚发的列表、丢掉进行中的投票），所以交接避开北京时间 19:00–24:00：按请求的时长会在这段时间里结束的那轮，要么提前到 18:55 结束，要么一直跑到 00:05（最长 5 小时 20 分，`kook_bot.plan_runtime`），启动时日志会写这轮跑到几点（UTC）。每轮结束时最后一步用 `gh workflow run kook_bot.yml -f chain=true` 拉起下一轮；接力的那轮在并发组里排队，等上一轮结束才开始。中途崩溃的那轮（已经在线 10 分钟以上）也会接力；启动 10 分钟内就失败（比如 token 失效）不接力，避免死循环。被 push 或手动运行接管而取消的那轮不接力。旧方案靠每小时 cron 排队，但 GitHub 会延迟甚至丢弃定时触发，实测轮与轮之间出现过 7.7h→21.5h 的空窗。
- **兜底（guard job）**：机器人那个 job 没有正常结束时（Runner 掉线、超时、接力那一步失败），同一个 workflow 里的 `guard` job 会在一台新 Runner 上检查：没有下一轮在跑或排队，就补拉一轮。被接管而取消的那轮、10 分钟内就结束的那轮不补拉。兜底放在同一个 workflow 里，是因为由 GITHUB_TOKEN 拉起的运行（也就是每一次接力）结束时不会触发 `workflow_run`，2026-12-05 在生产里确认过，单独的看门狗 workflow 收不到这些事件。
- **看门狗**：`.github/workflows/kook_bot_watchdog.yml` 只剩 cron `23,53 * * * *` 和手动触发，作最后一道保险：没有机器人在跑或排队就补拉一轮。这个仓库的定时触发实测要隔 5 到 24 小时才来一次，所以只能兜底。`push` 到 `main` 和手动 Run workflow 会立刻接管。
- **交接补答**：新一轮启动时，最近 10 分钟（`KOOK_CATCHUP_SECONDS`）内、没有被机器人回复引用过的 @消息会被补答。机器人每条回复都引用原消息，所以靠引用判断“答没答过”。
- **触发**：`@机器人`、角色提及 `(rol)...`、或裸说 `今晚玩啥 / 玩什么 / 推荐 / 联机游戏`。
- **对话**：条件不足时只追问一轮（人数/恐怖接受度/预算，外加可选的时长），补齐后直接出结果；`4人 不恐怖 50以内 短局` 这种一句带全的直接推荐；时长会传进排序（`短局` 压低生存建造类）。
- **其它指令**：`潜力demo / 小而美`（直接出潜力新 Demo 雷达）、`搜 <名字>`、`详情 <appid>`（与 MCP 共用同一张证据卡）、`玩过/避雷 <appid>`、`第2个不好玩，推荐点别的`、`换一批`、`就玩第2个`、`撤销`、`统计`（`选中率` / `推荐统计` 不用 @ 也行）。
- **对上一批表态**：`都玩过了，换一批`、`这些都不想玩`（整批）；`第2个不好玩`、`1和3都玩过了`、`前两个`、`最后一个`（按编号）；`浣熊模拟器玩过了`（按名字，“都”跟在名字后面时只算这一款）。整批玩过或不想玩会直接换一批新的，整批记录发一次 `撤销` 就一起撤回。@机器人 说的话随时都指这个频道的上一批（机器人交接重启前一直记得；交接不会落在 19:00–24:00）；不 @ 的话只在列表发出后 15 分钟内当作表态，免得把闲聊当指令；`这个不好玩` 也只在这 15 分钟内默认指第一款。`换一批` 不管隔多久都会跳过屏幕上那一批（以前超过 15 分钟会把同一批原样再推一遍）。名字对不上时（比如 `鸭子那个` 指 Let's Duck!），配了 LLM 就把编号列表交给它对一下，没配或它也拿不准就回一句「没听出说的是哪一款」，不瞎猜。
- **说定玩哪个**：商量好了直接说 `就玩第2个`、`那就第一个吧`、`定了，第3个`、`选2`，或者说名字 `决定玩鸭子那个`。说名字要带「就玩 / 决定 / 定了」这类词，免得把 `今晚玩生存的` 这种新请求当成选中。机器人把这款记成本群的 `picked`，和投票胜出一样：这批的投票卡还开着就直接结束、以这款胜出；已经结束（比如没人投）就把那次投票改成这款胜出，结束原因记为 `declared`；这批没有投票卡（私聊、投票关闭、临近交接）就只记选中。不 @ 的话只在列表发出后 15 分钟内算数；`第2个不错`、`要不第2个吧`、`第2个怎么样` 这种还在商量的话不算。记错了发 `撤销 <AppID>`。以前这些话都会被当成新请求，机器人反问「几个人玩？」。
- **群投票**：频道里每出一份新列表（推荐、`换一批`、`第2个不好玩，推荐点别的`、`潜力demo`），机器人接着发一张卡片，每款游戏一个「投这个」按钮，编号和列表一致。
  - 每人一票，点别的就是改票；点完会收到一条只有自己看得见的临时确认，凑齐人数的那一票直接开奖。
  - 到时限（默认 3 分钟）或投票人数达到这次请求的人数（`4人` 就是 4 人投完）时开奖：卡片换成各游戏票数，再发一条结果消息。票最多的胜出；平票取推荐顺序靠前的，结果里会注明。没人投就只把卡片标成结束，并提示「定了的话 @我 说「就玩第N个」」。投票期间又出了新列表，旧投票作废。
  - 卡片上也写着可以直接说 `就玩第2个`（见上一条「说定玩哪个」）。说定的游戏直接胜出，卡片标成「定了 · 某游戏」，不再另发结果消息（机器人的回复已经说了）。
  - 私聊不发投票卡。卡片发送失败时只剩原来的纯文本列表，其它指令照常。
  - 胜出的游戏记成本群的 `picked`，和玩过/避雷一起存在 bot-state 分支的 `state/user_log.json`，`已记录` 里显示「🎯 本群选中」（投票胜出和群里说定的都算）。`picked` **不会**把游戏排除出以后的推荐，也不会覆盖已有的玩过/避雷记录。单独发 `撤销` 只撤最近一次玩过/避雷/想玩（那次记了整批就撤整批）；撤销投票结果要发 `撤销 <AppID>`。
  - 每次投票（选没选出都算）追加到该群的 `vote_log`，最多留 200 条：候选 AppID（按推荐顺序）、各自票数、投票人数、胜出者和它的名次 `rank`、是否平票、结束原因（`quorum` 人齐 / `timeout` 到时 / `superseded` 被新列表替换 / `declared` 群里说定，这时同一条记录会被改写）、这份列表怎么来的 `trigger`（`fresh` 新条件 / `reroll` 换一批 / `feedback` 说不好玩后重推），以及当次筛选条件。
  - 配置：`KOOK_VOTE_SECONDS` 是投票时长（秒，默认 180，设 `0` 关闭投票卡）；`KOOK_VOTE_QUORUM` 是多少人投完提前开奖（默认 `0`，即用请求里的人数）。workflow 从仓库 Settings → Variables 读这两个值，不设就用默认。
  - **交接会丢掉进行中的投票**：投票只在当前这轮机器人的内存里。每轮约 5 小时交接一次（不落在 19:00–24:00），或 push 到 main、崩溃重启时，进行中的投票直接丢弃、不记录；旧卡片的按钮失效，点了会收到「投票卡已失效」的临时提示。为了少丢，离本轮结束不到「投票时长 + 15 秒」时不再发投票卡。按钮点击只经 WebSocket 送达，网关断线期间的点击也会丢。
- **推荐统计**：发 `统计`，机器人用本群近 30 天的 `vote_log` 算出推荐好不好用（`stats.py`）：
  - **选中率**：开黑的晚上里有几晚定下了游戏（投票选出或群里说定；北京时间，凌晨 6 点前算前一晚）；另给每批列表的选中率，并注明其中几次是群里直接说定的。
  - **换一批**：换一批、说不好玩后重推各几次，平均每晚换几次；每次选中前平均看了几批，第一批就选中几次。
  - **名次**：胜出的是推荐里的第几名，榜首胜出占多少。榜首常赢，说明排序对得上口味。
  - 另有：最常选中的游戏、选中后标了玩过的比例、每次投票几人参与、没人投和平票的次数。
  - 只统计频道里开过投票卡的列表；私聊、关掉投票时的列表不计。加 `trigger` 之前的投票算“早期记录”，不计入换一批。
  - 汇总所有群：`python scripts/report_stats.py`（直接读公开的 bot-state 分支，`--json` 输出数字，`--days 0` 看全部）。
- **可靠性**：回复按 1800 字符分片发送（KOOK 有长度上限，之前 3979 字的整条回复会被拒收且无报错）；跳过 15 分钟以上的旧消息，重启不会补答昨晚的聊天；每片打印 `http=/code=/len=` 便于排查；云端记录写入失败会打印 GitHub API 的具体报错。
- **密钥**：`KOOK_TOKEN`（Actions Secret，Libsodium SealedBox 加密上传）；可选 `LLM_API_KEY`/`LLM_BASE_URL`/`LLM_MODEL`（任一 OpenAI 兼容服务），用来兜底解析关键词认不出的说法，以及把俗称对到上一批里的游戏；没配时机器人只按关键词解析，认不出就追问一轮。意图解析和中文简介共用 `llm.py`。

## 五、目录

```
src/coop_night_picker/
  constants.py     # 档位映射、标签字典、FRIENDSLOP_FEEDS、CURATOR_SOURCES、负面词表
  steam_client.py  # HTTP 适配层：主机回退、磁盘缓存、限速重试；社区评测页抓取
  extractor.py     # 解析鉴赏家列表 / 商店页 / 评测 JSON / 社区评测卡片，生成引文与避雷原因
  engine.py        # 唯一的筛选 + 今晚适配度排序 + 档位分组（快照、实时回退、雷达共用）
  render.py        # KOOK 兼容的 Markdown：推荐列表、Demo 雷达、证据卡；群投票卡片 JSON
  llm.py           # OpenAI 兼容的小客户端（LLM_API_KEY / LLM_BASE_URL 指定的服务商）
  db.py            # SQLite schema 与迁移、upsert、search、snapshot_meta
  server.py        # FastMCP 工具 + 云端快照回退 + 引文挑选
  state_store.py   # bot-state 分支上的群记录：玩过/避雷/想玩/选中 + 投票日志 vote_log
  stats.py         # 从 vote_log 算推荐质量：选中率、换一批次数、胜出名次
  kook_bot.py      # 意图解析、会话状态、分片回复、WS+REST 双通道、交接补答、群投票
scripts/
  build_snapshot.py / verify_snapshot.py / create_offline_fixture.py
  probe_network.py  # 四组网络/代理组合探针，输出 Clash 规则与降级建议
  report_stats.py   # 所有群的推荐统计（读 bot-state 分支）
  run_kook_bot.py
data/games.sqlite   # 由 CI 生成并提交；本地可缺省
```

## 六、本地安装

```powershell
python -m pip install -e .
$env:PYTHONPATH="src"
python -m unittest discover -s tests -q   # 193 tests
python -m coop_night_picker.server         # MCP
```

GitHub 上，`.github/workflows/tests.yml` 会在每个 PR，以及改动了代码、脚本、测试或 workflow 的 main 推送上，自动跑同一套测试。

MCP 客户端配置：

```json
{
  "mcpServers": {
    "coop-night-picker": {
      "command": "python",
      "args": ["-m", "coop_night_picker.server"],
      "env": { "PYTHONPATH": "F:\\个人项目\\暂定\\coop-night-picker\\src" }
    }
  }
}
```

环境变量：`COOP_NIGHT_PICKER_DB`、`COOP_NIGHT_PICKER_USER_LOG`、`COOP_NIGHT_PICKER_CLOUD_DB_URL`、`COOP_NIGHT_PICKER_DISABLE_CLOUD`、`STEAM_PROXY`、`STEAM_HOST`、`STEAM_CACHE_DIR`、`KOOK_TOKEN`、`KOOK_MAX_RUNTIME_SECONDS`、`KOOK_MAX_MESSAGE_AGE_SECONDS`、`KOOK_CATCHUP_SECONDS`、`KOOK_VOTE_SECONDS`、`KOOK_VOTE_QUORUM`、`LLM_API_KEY`、`LLM_BASE_URL`、`LLM_MODEL`。
