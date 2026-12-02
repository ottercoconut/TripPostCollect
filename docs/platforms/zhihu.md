# 知乎

知乎正式抓取服从[正式抓取执行契约](../formal-crawl-contract.md)。本文只维护知乎的登录、详情、字段和
图片资产差异。

## 入口与类型

- 正式入口：`crawl_runner.py` 经 `mediacrawler_crawl.py` 启动根包 worker（`trippostcollect.platforms.entry`）
  执行知乎搜索，实现位于 `src/trippostcollect/platforms/zhihu/`。
- 登录态必须具有经关闭重开复验的 `d_c0/z_c0` Cookie snapshot。
- 持久 profile 是知乎登录态的唯一权威来源。worker 不向浏览器注入快照 Cookie（注入会用无
  expires/httpOnly/secure 的副本覆盖 profile 中的实时 `z_c0`）。登录复验只截获页面自己发出的
  `/api/v4/me`（首页和搜索页加载时都会自己请求它，#185）：截获不到，或响应不是 HTTP 200 且同时带
  `uid` 与 `name`，即以 `runtime_failed/login_required` 运行级阻断结束，不在本轮重新登录；操作人先运行
  `scripts/login_warmup.py --targets zhihu` 再重跑。详情从点击打开的新标签读取页面状态（#185）。
  正文图仍用浏览器外 CDN：UA 取自浏览器，Referer 固定为 `https://www.zhihu.com/`，不带 Cookie，不经第三方代理。搜索、详情和作者都改为
  页面取数之后，图片客户端不再读取或保存 Cookie（#185）。
- 启动浏览器时不强制 User-Agent，浏览器自报真实 UA；httpx 请求头的 `user-agent` 在首页加载后经已登记的
  状态脚本读取 `navigator.userAgent`，与 warmup 登录时同一浏览器一致，不写死版本串（#127）。正式轮走 CDP，
  复用持久 profile 的默认 context；外部 Chrome 以 `--accept-lang=zh-CN`、原生窗口 1470×956 和
  `TZ=Asia/Shanghai` 启动，标准模式及 CDP 失败回退也经共享 `launch_profile_context`，不再用 viewport
  模拟设备（#142）。行为证据 `runtime_fingerprint` 同时记录 `languages`、`timezone`、真实 screen 与 DPR。
- 只接受 answer 和 article；zvideo 在搜索解析阶段丢弃，只计为已处理候选并进入候选记忆，不写项目 JSONL。
- 去重键为内容 ID，answer URL 同时保留 question ID。
- 行为阶段必须在本轮真实关键词搜索页完成。首页导航超时只记警告，登录仍以被动截获的 `/api/v4/me`
  为准；最终以页面取数结果、字段和阻断证据决定结果。

## 正文、作者与详情

- 每条未知候选都在搜索页点击标题，在新标签打开详情（#185）。回答页是
  `https://www.zhihu.com/question/{qid}/answer/{aid}`，文章页是 `https://zhuanlan.zhihu.com/p/{id}`。
  搜索结果里正文已经完整的候选也打开，正文、图片、点赞、评论、收藏和发布时间都以详情页为准。
- 详情数据是新标签里的页面状态 `script#js-initialData`：回答取 `initialState.entities.answers.{id}`，
  文章取 `initialState.entities.articles.{id}`。点赞是 `voteupCount`，评论是 `commentCount`，收藏是
  `favlistsCount`（入库 `collected_count` → `post_favorites_count`）。这三项缺键为 NULL，
  不补 0；键上的 0 仍记为 0。缺任一项按字段 profile 判为不合格。
- 分享数平台不提供（#188）：网页端 `reaction.statistics.shareCount` 对任何内容都是占位 0（同组 `pvCount`
  也是 0、`republishers` 为空），页面与手机端都不显示分享数，页面自身请求里也没有非 0 的分享字段。
  知乎不读取该键，`post_shares_count` 为 NULL，分享不是知乎必需项。
- 详情标签停留随机 2–3 秒（账本阶段 `note_detail`；#227，操作人 2026-11-25 认可）。一次详情滚动算在停留内，
  滚动更久时实际停留等于滚动耗时，账本仍记抽样值。然后在关闭前点击作者名。个人作者页是
  `https://www.zhihu.com/people/{url_token}`，机构号作者页是 `https://www.zhihu.com/org/{url_token}`
  （#202）。两者都在新标签打开，数据仍是 `script#js-initialData` 的
  `initialState.entities.users.{url_token}`，结构相同，含粉丝、关注、作品数和标识。只点击路径正好是
  `/people/{token}` 或 `/org/{token}` 的主页；可以带查询串或片段，`/org/{token}/answers`、
  `/people/{token}/followers` 这类子页不点。点作者前先写一段 `creator_profile` 停顿（1–2 秒）；作者标签
  再停留后关闭：同一轮内首次取到某作者（`people` 或 `org` 加 token）的资料后停留随机 5–9 秒，第二次起 2–3 秒
  （#227），资料没取到的访问不算首次；每条详情仍各自点击作者、各自登记访问。随后回到详情标签，再关闭详情标签回到搜索页。点击、页面状态读取、停留和关闭都写入
  访问账本。`url_user_id` 取作者页 URL 的 token。
- 同一轮内相邻两次打开详情（点击或 `navigate`，含候选级重试）至少间隔随机 8–12 秒，从上一次打开时算起。
  正常一条详情加作者页本来就超过这个间隔；落到 404、首页等页面时不读页面、不停留，没有这个下限会在一两秒内
  连开下一个（#209 实测：准入 662 次相邻打开中 102 次不到 2 秒，多数是连续落到 `https://www.zhihu.com/404`）。
  这段等待只写 worker 日志（`detail open spacing`），不写访问账本。
- 每条入库记录带 `content_visit_refs`：`ledger_id`、`search_results`、`note_detail`、`creator_profile`、
  `images`。访问阶段统一用这些链名；正文来源字段仍是 `answer_detail` 或 `article_detail`。知乎已纳入
  访问门禁，正式记录要过 `content_visit_ok`（#185）。指定 URL 的修复链没有搜索访问：详情由 `navigate`
  打开，仍读页面状态。
- 没有 `/people/{token}` 或 `/org/{token}` 作者主页链接，或作者页状态里没有该用户，是候选级失败（`author_link_missing` /
  `author_profile_missing`），按 3 次、间隔 1 秒重试后写 `candidate_skipped` 并进入已处理记忆。作者页落到
  登录或安全验证，沿用详情页的同一组 URL 与可见特征，是运行级阻断。可见文字（“安全验证”“人机验证”
  “请完成验证”“拖动滑块”“密码登录”）只认 `.ContentItem` 之外、不超过 40 字的短文本块（#253），回答正文里的
  同样字句不判阻断；`.signFlowModal` 与 URL 判定不变。
- 匿名作者（#256）：详情页状态里作者 token 为空，或 token 不合法且作者 `id` 为 `0`/`anonymous`、昵称为“匿名用户”，
  记 `author_anonymous`，不重开详情，写 `candidate_skipped` 并进入已处理记忆；修复与准入链同样只打开一次。它是作者字段
  无法满足，不是内容不可得，不写入 `content_unavailable_targets`。token 合法但页面上找不到作者链接，仍按
  `author_link_missing` 重试。
- 详情只有在页面状态能解析出目标 entity 且正文非空时，才写 `content_detail_status=detail_observed`，
  来源为 `answer_detail` 或 `article_detail`。历史记录仍可能是 `search_content`。已观察且来源属于受信任
  详情来源的回答/文章允许零张正文图（#191）；有图时全部权威正文图仍须下载并校验。详情未观察仍是
  `content_detail_unobserved`，不另记 `missing_content_image`。`request_failed`、`parse_failed` 和旧产物缺状态
  都属于 `content_detail_unobserved`。zvideo 仍在搜索解析阶段丢弃。
- `title`、`desc` 和 `excerpt` 不能替代正文。
- 正文 `content_text` 保留块级换行并剔除 figure/figcaption；图片说明文字不进入正文。
- 作者粉丝以作者页 `followerCount` 为准，`author_followers_source=author_page`，并要求
  `followers_observed=true`；缺键不能补 0。关注数取作者页 `followingCount`，缺键为 NULL，不补 0；键上的 0
  仍记为 0。作品数 `author_posts_count` 是 `answerCount + articlesCount`，两者任一缺失则为 NULL。
  `answerCount`、`articlesCount`、`pinsCount`、`questionCount` 四个原值写入 `author_json`，缺键不写、不补 0。
- 认证只认作者页用户实体（#193、#205）。机构号只认该实体的 `isOrg` 为严格布尔 true，不用 `userType`、`/org/`
  路径或 `orgVerifyStatus` 推断；读不到作者页、没有用户实体时不改认证。机构号一律 `author_verified=1`，
  `verified_text` 以“机构号”开头：已通过的 `identity_org` / `identity_people` 有 `description` 时写成
  `机构号、<原描述>`（多项仍按出现顺序去重，用“、”连接，机构项排在个人项之前），没有描述时写成 `机构号`。
  `badgeV2` 缺失或结构不对时，机构号仍写 1 与 `机构号`。非机构号保持 #193：`detailBadges` 里存在 `type` 为
  `identity`、`detailType` 为 `identity_org` 或 `identity_people`、且 `badgeStatus` 为 `passed` 的项时，
  `author_verified=1`，`verified_text` 为这些项的 `description`。有字典 `badgeV2` 且 `detailBadges` 是列表、
  但没有上述两类时，`author_verified=0`，`verified_text` 为空。没有 `badgeV2` 或结构不对时不推断，两列为空。
  搜索结果上的 `verify_bayes` 与 `badge_v2.title` 不是认证来源。作者页路径不参与认证判断。
  其余标识（`badgeV2`、`badge`、`userType`、`isOrg`、`vipInfo`）去掉键名含 `icon`、`url`、`avatar`、`image`
  的键后写入 `author_page_badges`，只进入 `raw_sample_json`，不进入 `author_json`，不新增数据库列。
- 作者平台 ID 保存 author/member 原始 `id`（记录字段 `author_platform_id`，入库只写同名列），昵称保存 `name` 原文；
  `url_token` 另存为 `creator_url_token`，不作为平台 ID。作者页确认后，`author_profile_url` 按实际打开的路径写成
  `https://www.zhihu.com/people/<url_token>` 或 `https://www.zhihu.com/org/<url_token>`。
- 作者简介取 author/member 的 `headline`，写入 `author_description`。认证口径见上一条。
- 详情候选级失败（找不到标题卡片、新标签没打开、页面状态里没有目标实体、实体没有正文）按 3 次、
  间隔 1 秒有限重试，然后写 `candidate_skipped` 并进入已处理记忆。登录页、安全验证页，以及
  page/context 被关闭，是运行级阻断，不写 seen。登录与验证的 URL 和可见特征是待实测的假设，写在
  `detail_page.py` 的常量里。
- 搜索点击与修复直开（准入以外，#254）在登录与安全验证判定之后先看落点：直开导航 HTTP 404，或最终地址是
  `www.zhihu.com/404`，记 `detail_not_found`；最终地址是知乎首页记 `detail_redirect_home`。二者不读页面状态、不重开
  （只打开 1 次），发现阶段写 `candidate_skipped`（`retryable=false`）并进入已处理记忆。点击打开的新标签没有导航
  响应，只看最终地址；`zhuanlan.zhihu.com/404` 等其他落点仍按上一条处理。
- 搜索阶段的运行级失败保留各自错误码。搜索响应里的 401/403（`login_required`）和 429（`rate_limited`）
  仍不重试。
- 搜索和详情都不再走浏览器外 HTTP（#185），因此不再从 `request()` 产生 `network_unreachable`。
  正文图片下载仍按 `image_download_retryable`；图片请求的 401/403 与 429 仍是运行级
  `image_auth_required` / `image_rate_limited`。
- 日志只记录内容 ID、类型、计数和状态码；不打印整条记录、search_v3 原始响应或 `/me` 响应。作者头像
  只在内存中用于排除正文图候选，不进入 `model_dump` 和项目 JSONL。

## 正文图片与资产键

正文图只来自最终 answer/article HTML 归一后的 `image_list`。`zvideo`、`/equation` 公式图、头像、
作者主页、封面和搜索预览在候选阶段排除。已观察的纯文字回答/文章 `image_list` 为空，不下载、不登记
`cdn_direct`，入库 `post_images_count=0`（#191）。

同一张图会同时出现原图 `picx.zhimg.com/v2-<32位十六进制>_r.jpg` 与缩略
`pic*.zhimg.com/50/v2-<同一哈希>_720w.jpg`（#187）。生成 `image_list` 时按 `v2-<32位十六进制>` 合并，
只保留一张，并占该组在正文中首次出现的位置；顺序按各组首次出现排列。优先级为 `_r` > 无后缀 >
`_1440w` > `_720w` > `_b`，其他未知后缀排在 `_b` 之后。同优先级保留先出现的 URL。非 `v2-` 形态，
以及非 `zhimg.com` 域名，不参与这次合并，仍按完整 URL 去重。`image_list`、`image_count`、
`image_assets`、manifest 和访问账本的 `cdn_direct` 只含保留的那张，不再下载被合并掉的缩略图。

非 `v2-` 的 `zhimg.com` URL 仍按稳定资源路径去掉 `_r`、`_<width>w` 等已知变换后缀后保留首次 URL，
不重复下载。该规则不作用于外部域名，不使用感知哈希或视觉相似度。

zhimg CDN 图片请求只发浏览器 UA（经状态脚本读取的 `navigator.userAgent`）、图片类 Accept 和 `Referer: https://www.zhihu.com/`，不带 zhihu.com Cookie 和 API
签名头，也不经第三方代理。每张成功下载的正文图在访问账本以来源 `cdn_direct`、规则
`zhihu.content_image` 登记状态码、资产键和 sha256，供门禁 R5 与 manifest 对账。同一帖的正文图最多
3 张并发下载（#227），帖与帖之间仍逐条；登记时间是该张完成时刻，`content_visit_refs.images`、staging 与 manifest 按
`source_index` 排列。单张的有限重试与退避不变；失败与阻断的取舍同[抖音](douyin.md)。平台层写
staging/manifest，根项目再执行通用字节复验、同帖 SHA-256 去重、晋升和事务。

历史 manifest 中旧 zhimg URL 变体的严格兼容条件见[数据持久化](../data-persistence.md)；它只用于
恢复复验，不改变当前候选投影。

## 搜索响应

搜索只消费本轮搜索页自己发出的 `/api/v4/search_v3`（#185）。保留打开搜索页的方式：导航到本轮关键词的
搜索页，并在该页完成行为阶段。第一页是页面加载时自己请求的那一次响应；之后每次先写翻页停顿，再用
`social_high_risk` 的一次真人分段滚动触发下一页，然后等待这次响应。滚动最多 8 次，每次滚动后等待 8 秒；
首页读体最多等 15 秒。在这段等待内截获不到，就以 `runtime_failed`、`stop_detail=browser_search_response_missing`
结束。不改走浏览器外请求，不猜深页，也不能把“没截获到”解释为来源耗尽；缺失页的候选不写入已处理集合。

搜索页导航、翻页停顿、滚动和 `search_v3` 截获写入访问账本。每条搜索访问带连续 `search_page`（从 1 起）、
`is_target=true`、`has_more`（末页为 false）、`search_session` 和 `filter_signature=type=content`。来源耗尽
停止事件带最后一页的 `source_visit_id`。详情、作者和正文图也都记入同一本账本：详情与作者是页面状态，
正文图是 `cdn_direct`（状态码、资产键、sha256）。知乎 discovery 链是
`search_results → note_detail → creator_profile → images`。

## 发现与诊断

来源耗尽只认 search_v3 原始响应的 `paging.is_end is True`，停止细节为 `paging_is_end`，批次
`source_has_more` 取自响应。过滤后为空（例如整页都是 zvideo 或非内容卡片）但 `is_end=false` 的页
照常完成批次并翻到下一页，`raw_batch_count` 记原始条数。响应缺 `paging` 或 `data`、`data` 为空却未
声明 `is_end=true`、HTTP 404 都以 `runtime_failed/search_response_invalid` 结束，不推断为耗尽。
2026-10-30 之前按“过滤后空页”记下的 `empty_page` 耗尽结论不可信，需重新扫描。

每轮从搜索第一页滚到 `is_end=true`（#185）。不按保存页码恢复深层前沿，也不做顶部有限刷新。数据库已有
ID、累计摘要中的有效 ID 与持久已处理候选在详情和图片请求前滑过。runner 不把 checkpoint 转成
`--start-page`、`--top-refresh-max-pages` 或 `--discovery-source-exhausted`；child 收到这些参数直接以
`zhihu_full_scan_rejects_resume_args` 报错。运行级失败时的未完成累计摘要仍经 `--resume-summary` 合并，
下一轮取得 `is_end=true` 后一次性入库。checkpoint 仍写入本轮最后页码与停止原因供审计，不作续跑起点。

批次使用 `stagnation_basis=valid_new` 记录诊断计数：只有批次没有新增满足正式字段 profile、且
数据库中不存在的有效记录时才累计；新无效候选、重复候选和数据库已有记录都不能重置该计数。
该计数不触发停止，正式完成只接受来源耗尽。

重新核验一组已知 answer/article URL 时，使用根执行器的
`--zhihu-detail-urls-file <JSON数组文件> --no-import` 诊断模式。它不写正式 checkpoint 或数据库，
也不能作为正式轮次完成证据；不要绕过根执行器直接运行 worker 入口。

历史库回填走 `scripts/repair_post_details.py`，知乎另有三种专用模式（两两互斥；默认模式见下文）。建议先分别 dry-run，再去重，去重完成后再刷新。写默认库前加 `--confirm-default-db-repair`。非 dry-run 会先做 SQLite 一致性备份。

离线图片去重（`--dedupe-images`）不访问平台。每条知乎帖子的 `image_role='content'` 行按与解析器相同的规则合并：同一 `v2-<32位十六进制>` 只留一张，优先级 `_r` > 无后缀 > `_1440w` > `_720w` > `_b`。解析不出 v2 哈希的 URL 原样保留。被淘汰的图片行删除，保留行的 `image_index` 从该帖原来的起始值重新连续编号，`post_images_count` 重算。`raw_sample_json` 不改，与 #184 迁移一样保留原始证据。被淘汰行的本地文件只在没有任何其他 `web_post_images` 行仍引用同一 `local_path` 时，移动到 `data/backups/post_detail_repair/<run_id>/media/<原相对路径>`，不删除。改写在一个事务里。`--dry-run` 只输出计划。重复执行变更数为 0。

```bash
source .venv/bin/activate
python scripts/repair_post_details.py \
  --platform zhihu \
  --dedupe-images \
  --dry-run
```

```bash
source .venv/bin/activate
python scripts/repair_post_details.py \
  --platform zhihu \
  --dedupe-images \
  --confirm-default-db-repair
```

全量刷新（`--refresh-all`）选择 `json_type(raw_sample_json, '$.author_page_badges') IS NULL` 的知乎行，不论 `content_detail_status`。豁免表 `post_detail_repair_waivers` 中的行仍拒绝。`--post-id`、`--max-items`、批次、计划、执行状态、备份和中断处理与默认修复相同。作者页读到后总会把 `author_page_badges` 写入 `raw_sample_json`，没有标识时为 `{}`，重跑因此跳过已刷新行。作者页没读到的记录不合格，不会入库。

刷新后的粉丝、粉丝来源、`followers_observed`、关注、作品数和认证必须来自本次作者页。旧行只在详情缺少创建时间时回填 `published_at`。恢复只认 `answer_detail` / `article_detail`；纯文字回答/文章没有正文图也算恢复（#191），并要求 `author_followers_source='author_page'` 且已有 `author_page_badges`。当前详情路径不再产生 `search_content`。候选失败的行保持原值，不删除；摘要逐行给出已刷新、候选失败和被拒绝。

```bash
source .venv/bin/activate
python scripts/repair_post_details.py \
  --platform zhihu \
  --refresh-all \
  --keyword 青岛旅游 \
  --batch-size 20 \
  --dry-run
```

```bash
source .venv/bin/activate
python scripts/repair_post_details.py \
  --platform zhihu \
  --refresh-all \
  --keyword 青岛旅游 \
  --batch-size 20 \
  --confirm-default-db-repair
```

按已见 ID 准入（`--admit-seen`，#209）把指定知乎任务 seen 表中尚未入库的回答作为新行补进库。目标取自
`--admit-seen-job <job id>`（可重复）对应的 `crawl_discovery_seen_candidates`，只取纯数字 ID，排除已入库、
`crawl_discovery_candidate_exclusions` 中的 ID 和 `--exclude-post-ids-file`（JSON 字符串数组）中的 ID。每条的
`keyword` 取该 ID 最早 `first_seen_at` 那条候选所属任务的 `params_json.keyword`，取不到时以
`admit_keyword_missing` 拒绝，不猜。目标没有旧行，不带任何回落字段。

每条按 `https://www.zhihu.com/answer/{id}` 以 `navigate` 打开，最终地址必须是同一回答的
`/question/{qid}/answer/{id}`，问题 ID 只取最终地址；随后照常读 `js-initialData`、停留、真实点击作者页，正文图
走已登记的 CDN 直连。纯文字回答也入库（#191）。
落到首页（`admit_redirect_home`）、文章页（`admit_redirect_article`）、404（`admit_not_found`：HTTP 404，或跳到状态码 200 的知乎 404 页 `https://www.zhihu.com/404`）或换成别的回答
（`admit_id_mismatch`）时，该 ID 记为不可得：不重试，不改开 `zhuanlan` 或其他地址，不计失败，列入运行目录
`unavailable_ids.json`，摘要给出 `unavailable_count`。落点无法识别（`admit_redirect_unexpected`）或页面状态读不到
目标回答时按普通候选失败处理；前者在 worker 日志里记下落点形状（主机加路径，四位及以上的数字段换成 `{id}`，三位以内的数字原样保留，不含查询）和状态码，供取证。导入只插入新行，同 ID 已存在时跳过（`already_present_rows`），不覆盖。一批里一条都没入库（全部不可得或候选失败）时，访问门禁不因没有可核验的记录判节奏失败（#209）。准入不写
seen、排除表、checkpoint 或 discovery 事件；摘要 `selection` 为 `admit_seen`。不能与 `--refresh-all`、
`--dedupe-images`、`--keep-stored-images` 同用。

```bash
source .venv/bin/activate
python scripts/repair_post_details.py \
  --platform zhihu \
  --admit-seen \
  --admit-seen-job <job id> \
  --keyword 青岛旅游 \
  --batch-size 20 \
  --dry-run
```

正式运行把 `--dry-run` 换成 `--confirm-default-db-repair`。确认不可得的 ID 写入数据库表 `content_unavailable_targets`（#258），
以后各模式自动排除；`--exclude-post-ids-file` 仍可额外排除，已入库的 ID 会自动排除。

知乎所有修复模式（默认、`--refresh-all`、准入）都单列不可得（#254）：除上面的准入落点码外，`detail_not_found`、
`detail_redirect_home` 也不计候选失败，列入 `unavailable_ids.json` 与 `unavailable_count`；`--refresh-all` 逐行结果为
`unavailable`；全部不可得时不判没有进展。子进程在各模式都写 `zhihu_repair_outcomes.json`，这两个码的
`evidence_source` 为 `zhihu_detail`。

默认模式（不加上述三个开关）仍只处理非 `detail_observed` 的既有行。总控清单把既有内容 ID 与 answer/article HTTPS URL
严格绑定，detail 结果仍必须取得 `answer_detail` 或 `article_detail` 和作者页粉丝证据；有正文图时还要完整正文图，
纯文字回答/文章可以没有正文图（#191），再走媒体晋升与 SQLite 事务。
详情解析必须在页面结构化 JSON 中按请求 ID 精确选取非空 answer/article entity，不能取实体字典中的
第一项或把标题、空对象标为已观察。单帖正文图下载失败只跳过该候选并继续同批后续目标；只有授权、
频控和登录等运行级错误才中止批次。该修复入口不写搜索 checkpoint，完成含义只覆盖清单中的旧行。
