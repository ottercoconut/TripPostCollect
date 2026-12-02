# 正式抓取运行手册

本文只维护操作命令、恢复动作和检查顺序。来源耗尽成功谓词、错误分类与候选记忆语义以
[正式抓取执行契约](formal-crawl-contract.md)为准；平台特有步骤以 `docs/platforms/` 为准。

## 通用平台执行顺序

B站、微博、抖音和知乎只从 `crawl_runner.py` 正式执行。先验证登录态：

```bash
source .venv/bin/activate
python scripts/login_warmup.py --targets all
```

冻结到期任务计划：

```bash
source .venv/bin/activate
python scripts/crawl_runner.py \
  --dry-run \
  --max-jobs 5
```

只验证一个已启用 job：

```bash
source .venv/bin/activate
python scripts/crawl_runner.py \
  --dry-run \
  --job-key <job_key>
```

dry-run 会同步调度表并写报告和 execution state，但不访问平台或写内容表。预期只有
`plan_frozen=completed`，其余四阶段保持 `frozen`，任务状态为 `planned`。确认配置、关键词、
来源耗尽策略、自动恢复位置、child 命令及 `scheduling` 后再正式执行：

```bash
source .venv/bin/activate
python scripts/crawl_runner.py \
  --max-jobs 3
```

通用 runner 默认使用 `--max-parallel-platforms 4`：本轮选中的不同平台并行，同一平台 job 串行；
`--max-jobs` 只控制选择数量。根摘要的 `scheduling.platform_lane_count`、`planned_workers`、
`effective_workers`、`execution_started`、`parallel_execution` 和 `lane_keys` 必须与冻结计划及运行类型
一致；dry-run 的 `effective_workers=0`、`execution_started=false`。资源诊断或逐平台排障需要串行时使用：

```bash
source .venv/bin/activate
python scripts/crawl_runner.py \
  --max-jobs 3 \
  --max-parallel-platforms 1
```

并行只覆盖 B站、微博、抖音和知乎通用入口；不得把小红书命令、账号租约或 profile 加入同一调用。
一个平台失败时读取该任务状态并停止其后续阶段，其他平台继续，最终摘要仍按调度选择顺序排列。

指定 job 时，正式命令使用与 dry-run 相同的 `--job-key`。正式结构化抓取固定抓到可验证来源耗尽，
不接受数量目标、候选硬上限、停滞停止或完成模式选择参数。

正式抓取不设任务级时长上限，配置与 CLI 都没有时限参数：通用 job 出现 `timeout_per_platform`、小红书
target 出现 `timeout_seconds` 即配置错误，中间层也不再接受 `--timeout-per-platform`。所有平台（含小红书）
统一使用代码常量 1200 秒的“无持久进展看门狗”，它不是从进程启动累计的总运行时限。execution state
事件、内容 JSONL、图片 manifest 或行为证据任一发生变化都会重置计时；因此只要来源耗尽抓取仍在推进，
就允许总运行时间超过该值。首次进展之前另加 240 秒行为预算。小红书网络恢复暂停与人工等待期间暂停
计时（见“登录”一节的网络恢复与人工等待说明）。所有受监控证据持续不变达到 1200 秒时才记录
`adaptive_search_stopped(runtime_failed, no_progress_timeout)`，尾批标记为不完整，禁止导入并从最后完整
批次恢复。看门狗收束先只向监督进程发送一次 SIGTERM，最多等待 20 秒让 child、
exporter 和浏览器退出；仍有进程组成员才发送 SIGKILL。摘要中的 `timeout_reason`、
`last_progress_age_seconds`、`forced_termination` 和 `timeout_state_event` 用于复核该路径。

通用 runner 的操作人中断（终端 Ctrl+C、对 runner 发 SIGTERM 或终端挂断 SIGHUP）只锁存首个信号，
锁存保持到进程退出，后续信号不改变原因与退出码；SIGQUIT 不处理。本段描述 `crawl_runner.py`
通用路径；小红书租约链路由 `xhs_runner.py` 的 LeaseGuard 向中间层进程组发 SIGTERM，中间层使用
同一转换并只向 exporter 转发一次（见 `docs/platforms/xhs.md`）。

- 信号路径：`mediacrawler_crawl.py` 中间层和 worker 各在独立会话中运行，终端信号只到 runner。runner
  只向运行中的中间层发一次 SIGTERM；中间层入口把它转为可捕获中断（KeyboardInterrupt 子类，落在
  asyncio 任务内也会向外抛），再只向 worker 发一次 SIGTERM，worker 在自身清理流程中关闭它启动的
  浏览器。B站在中间层进程内运行，没有 worker，由中间层自身的退出流程关闭浏览器。中间层最多等
  20 秒让 worker 进程组退出，runner 最多等 40 秒让中间层进程组退出；超时才对中间层进程组 SIGKILL，
  并按中间层登记在 execution state 旁的 `<job_key>.json.process-groups.jsonl`（含启动标识）对仍匹配的
  worker 进程组 SIGKILL。
- 残留后代：中间层（或 worker）已退出、其后代仍占着上层 stdout/stderr 管道时，无论是否收到信号，
  上层在 5 秒内仍未读到 EOF 就收束残留：对退出进程自身进程组，以及 runner 侧登记且身份仍匹配的
  worker 进程组，每个目标只发一次 SIGTERM（登记组长仍在时只发给组长），runner 最多等 40 秒、中间层
  最多等 20 秒，仍在才 SIGKILL；随后再回收一次输出，仍不 EOF（后代已自建会话）就显式关闭管道。
  收束证据写入任务记录与 `run_summary.json` 的 `residual_process_groups`，runner stderr 输出
  `[residual_process_groups]` 行。
- 遗留风险：CDP Chrome 由 `runtime/browser_launcher.py` 以 `setsid` 自成会话、带 `--remote-debugging-port`
  启动，stdio 接 `/dev/null`，既不在中间层进程组，也不在登记的 worker 组内。调试端口由系统在
  `127.0.0.1` 上分配，不传 `--remote-debugging-address`，只监听本机回环地址。正常收束时由 worker 清理
  流程关闭；一旦走到强杀兜底，它不会因控制端断开而自行退出，launcher 也不再清理，会一直残留，须
  人工处理；残留期间调试端口仍对本机进程开放且没有认证，持有本轮登录态。B站在中间层进程内经
  Playwright pipe 启动的浏览器，在中间层被强杀后随 pipe 断开退出。
  systemd 等对整个 cgroup 同时发 SIGTERM 的场景，worker 与 Chrome 会直接收到信号，不符合“逐层一次”，
  worker 可能因第二次信号跳过清理。
- 强杀兜底后的残留核对与清理：先确认没有仍在运行的通用 runner、executor、worker 或 warmup（下方第一条
  命令，不加 `-l`，不打印完整命令行），再只读列出使用项目登录资料目录的 Chrome PID。
  Chrome 收到的 `--user-data-dir` 是 `core.paths` 解析出的物理绝对路径，所以匹配时用 `$(pwd -P)`，
  不用可能含符号链接的 `$PWD`。profile 位于
  `data/runtime/platform_sessions/<platform>/`（`cdp_profile`，共享 profile 时为 `profile`）：

  ```bash
  pgrep -f "crawl_runner.py|mediacrawler_crawl.py|trippostcollect.platforms.entry|login_warmup.py"
  pgrep -f -- "--user-data-dir=$(pwd -P)/data/runtime/platform_sessions/"
  ```

  第一条无输出时才清理第二条列出的 PID：先 `kill -TERM <pid>...`，等待数秒（例如 `sleep 5`）后用同样的
  `pgrep` 复核，确认仍有残留才 `kill -KILL <pid>...`。小红书临时 profile 不在这些目录，按其平台文档处理，不用此命令。
- 派发：首信号后排队 job 不再派发，不租约、不写 attempt、不启动 child，`crawl_jobs.status` 保持原值
  （通常为 `pending`），仅 execution state 写成中断终态、run_summary 记录为 `retry_wait`。已派发 job 若
  在启动前看到信号也不启动 child。信号前已结束且已被 runner 观察到的平台结果照常验证并保留；child
  退出若在锁存之后才被观察到，按中断处理。
- 终态：被收束 job 的 execution state 写 `runtime_failed:operator_interrupt:<SIGNAL>` 并 finalize 为失败，
  调度表记 `retry_wait/runtime_failed`，中断不累计失败次数；runner 不读取摘要、不更新 campaign、
  不写 `adaptive_search_stopped`。`run_summary.json/.md` 仍写出并标注 `interrupt`，runner 以
  `128+首个信号` 退出。中断终态写入 execution state 失败时不静默：任务记录写 `state_update_failed`，
  `run_summary.json` 的 `state_update_failures` 与报告列出该 job，runner stderr 输出
  `runtime_failed:operator_interrupt_state_update_failed:<job_key>: <错误>`；退出码仍为 `128+首个信号`
  （首因仍是操作人中断，保持信号退出约定），该 state 未落成中断终态，须人工核查后再续跑。
- 中间层已提交的数据：中间层在 worker 正常结束后会自行提交 checkpoint/seen（`persist_discovery_checkpoint`）。
  信号落在提交之前，checkpoint/seen 不推进，下轮从中断前的安全前沿恢复；落在提交之后、中间层退出
  之前，已提交的 checkpoint/seen 属于真实确认的数据，下轮从该前沿恢复，但 runner 不再更新 campaign，
  campaign 累计摘要与候选计数可能少记本轮。runner 判定完成不读取 campaign 计数，正式完成仍须由
  后续轮次自身取得 `adaptive_search_stopped(source_exhausted)` 证据。信号落在 SQLite 导入事务内、
  提交前时，按冻结契约整批回滚并在 child 摘要写 `sqlite_import_failed`，checkpoint/seen 不推进；
  中间层入口已锁存该信号，因此仍以 `128+信号` 退出并输出 `runtime_failed:operator_interrupt:<SIG>`。
- 日志：两层 child 的 stdout/stderr 在中断后同样落盘，runner 层位于 `<run_dir>/jobs/<job_key>/`，worker
  层位于 child 批次的 `logs/<platform>/`；写盘前两路共享头像审计，任一路命中即两路整体替换为同一审计标记。
  标记形如 `[TripPostCollect redacted child output containing author-avatar fields] stdout_lines=1
  stderr_lines=0 tags=[store.xhs.update_xhs_note]`：各路命中行数，加命中行开头（worker 日志前缀之后）的
  方括号模块标签，去重、最多 5 个，无标签或标签含头像词时记 `<untagged>`；命中行的其他文字不进标记（#80）。

只同步主配置：

```bash
source .venv/bin/activate
python scripts/crawl_runner.py --sync-only
```

状态位于 `data/runtime/crawl_execution_states/<run_id>/`。不得编辑状态文件补签阶段。

## 诊断入口

单平台字段或图片链路诊断可以直接运行 child，但不构成正式完成证据：

```bash
source .venv/bin/activate
python scripts/mediacrawler_crawl.py \
  --platforms weibo \
  --keyword 青岛旅游 \
  --download-images \
  --media-root temp/diagnostic_media \
  --no-import
```

诊断媒体根只允许项目 `temp/` 子目录。`--no-import` 不写 `data/media`、SQLite 或 checkpoint；不要
传已经禁用的 `--get-media`。`info_collection_benchmark.py` 只用于通用平台容量诊断，不接受小红书，
也不是正式完成证据。

## 运行前预检与备份

正式运行前检查数据库、staging 和媒体目录所在卷：

```bash
df -h data outputs
du -sh data/media outputs/mediacrawler_runs 2>/dev/null
```

空间不足时在 child 启动前停止，不要删除本轮 staging 或长期文件来勉强继续。

正式来源耗尽抓取依赖事务和内容寻址幂等，不要求每轮复制整库。批量修复、清理或人工 SQL 写默认库前，
必须建立 SQLite 一致性备份并记录 SHA-256：

```bash
mkdir -p data/backups
sqlite3 data/trippostcollect.sqlite ".backup 'data/backups/trippostcollect-before-<run_id>.sqlite'"
shasum -a 256 data/backups/trippostcollect-before-<run_id>.sqlite
```

## 通用平台历史详情修复

`scripts/repair_post_details.py` 默认只处理微博或知乎中已经存在、但
`raw_sample_json.content_detail_status != detail_observed` 的记录。知乎另有离线图片去重、全量刷新和按已见 ID 准入三种模式，见下文「知乎历史回填」。它不是新内容发现入口：每个 child
只接收冻结清单中的平台 ID 和详情入口，强制 `--no-checkpoint-write`，成功子集仍经过正文、作者粉丝、
图片 staging/manifest、行为策略、长期媒体晋升和 SQLite 事务门禁。修复时逐条保留原记录的关键词，
不会把本轮行为搜索词冒充原始发现词。

### 不可得记录（#258）

平台已确认不可得的目标写入 SQLite 表 `content_unavailable_targets`（迁移 26，按平台 + 平台内容 ID 唯一），
修复与回填的四种选目标方式（默认、`--refresh-all`、`--admit-seen`、`--fill-missing`）都自动排除，下次不再访问：

- 登记的码：微博 `detail_show_unavailable`、`detail_not_found`；知乎准入落点码与 `detail_not_found`、`detail_redirect_home`；
  抖音补缺的 `fill_target_not_in_post_list`、`fill_target_redirected`。
- 写入时机：批次循环结束后在一个事务内写入已正常结束批次的确认（之后中断或校验失败也保留）；被中断的批次、
  整批运行级失败的批次不写。证据只存短码与计数，不存 URL、正文或 Cookie。
- 摘要：`excluded_unavailable_count`、`selected_unavailable_rejected_count`、`remaining_excluded_unavailable_count`，
  写入结果在 `unavailable_record`。显式 `--post-id` 命中时记入 rejected，`reason=content_unavailable`；全部被豁免或
  不可得时按空操作完成（`no_actionable_repair_targets_all_excluded`）。
- 手工登记（历史回填用，只写表、不访问平台，正式库先备份）：

```bash
source .venv/bin/activate
python scripts/repair_post_details.py \
  --platform weibo \
  --record-unavailable-ids-file <JSON 字符串数组> \
  --unavailable-code detail_show_unavailable \
  --authorized-by <操作人> \
  --dry-run
```

正式写入把 `--dry-run` 换成 `--confirm-default-db-repair`。码必须属于该平台登记集合；ID 不在 `web_posts` 时也允许
（知乎准入的 ID 本来没有行）。

知乎详情只在本轮页面缺少创建时间时，从同一旧行回填 `published_at`（载荷里的 `created_time` 同样只用于补这个时间）。粉丝、粉丝来源、`followers_observed`、关注、作品数、认证以及其他作者字段必须来自本次作者页，不得从旧行带回。微博（#211）的粉丝、关注、作品数与简介同样必须来自本次详情页 `sideUser`，不得从旧行带回。抖音的修复入口已随 #222 删除，页面取数版跟踪于 #223。正文、图片和 `answer_detail`/`article_detail`/`desktop_detail` 来源仍必须来自本次详情访问。若补齐后仍无
有效详情，child 将本批标记为 `repair_no_valid_detail` 且不得把搜索载荷直接当作详情成功；无人值守总控
按下文规则记录该批失败并继续后续批次，只有运行级阻断才停止平台总控。

先检查通用平台登录，再按平台分别冻结计划。两个平台必须使用两个独立进程；不要在一个命令中混合：

```bash
source .venv/bin/activate
python scripts/repair_post_details.py \
  --platform weibo \
  --keyword 青岛旅游 \
  --batch-size 20 \
  --dry-run
```

dry-run 会列出当前可执行目标数、拒绝目标样本、批次数、每批 child 命令和冻结状态，但不访问平台、
不备份或写内容。正式运行默认写 `data/trippostcollect.sqlite`，必须显式确认；程序会在第一个 child
前自动建立 SQLite 一致性备份并记录 SHA-256：

```bash
source .venv/bin/activate
python scripts/repair_post_details.py \
  --platform weibo \
  --keyword 青岛旅游 \
  --batch-size 20 \
  --confirm-default-db-repair
```

知乎只替换 `--platform`。微博清单按 `https://weibo.com/{作者平台 ID}/{mid}` 绑定，没有作者平台 ID 的旧行被拒绝（#211）。单轮会按 `--batch-size` 扫描当前所有可执行待修复记录；
`--max-items N` 用于小批试跑，`--post-id ID` 用于精确重试。详情或图片候选失败只留下该旧记录继续
待修复，成功子集可以入库；运行级阻断（登录、验证码、频控、安全或策略、浏览器整体失败、运行权限
或行为证据失败）以及 SQLite、媒体持久化一致性失败会停止后续批次。
修复批次不设整轮墙钟上限，也没有批次时限参数；平台 child 的中间层沿用统一的 1200 秒无持久进展
看门狗，持续推进时批次运行时长不受限制，卡住时由该看门狗以 `no_progress_timeout` 收束。
操作人按 Ctrl+C（SIGINT），或总控收到 SIGTERM / SIGHUP 时，只锁存首个信号，不再启动后续批次。
child 在独立会话里，终端信号到不了它；总控向中间层发一次 SIGTERM。宽限是 40 秒，盖过中间层
自己等待 worker 的 20 秒和 5 秒回收。宽限后中间层仍在才 SIGKILL，并按它登记在本轮 execution
state 旁的 worker 进程组兜底强杀。stdout / stderr 先做头像审计再写入
`outputs/post_detail_repair/<run_id>/logs/batch-NNNN/`。尚未完成的 execution state 终结为
`runtime_failed:operator_interrupt:<SIGNAL>`。校验已经完成时不改写该状态，摘要状态跟随它。
两种情况都写 `run_summary.json` 的 `interrupt`，进程以 `128+首个信号` 退出。中断前已经判定的
运行级或持久化失败留在摘要 `error`，不被中断错误盖掉；`interrupt` 只说明退出原因。终端已经挂断，
或中断后的收尾查询失败时，仍写摘要再输出；输出端失效则改接 `/dev/null`，避免退出码变成 120。
没有更早的失败时，未完成目标保持未修复，可以稍后重跑。摘要 `error` 若是登录、验证或图片失败，
先处理那个原因。已有这类失败时，execution state 记下的是那个失败，不是 `operator_interrupt`。
本轮 worker 的执行事件写进这一份 execution state，文件变化也算无进展看门狗的进度，
`candidate_skipped` 这类事件会重置 1200 秒计时。看门狗停止时向同一份文件写
`adaptive_search_stopped`。各批次共用这一份 state：前面的批次已经写过该事件后，
后面的批次再超时会被跳过，返回 `terminal_event_already_present`。这个返回值只留在当次运行记录里，
没有别的代码读取，少的是这一条事件，不改变完成判定。
无人值守模式下，child 缺摘要、普通详情运行失败或 `repair_no_valid_detail` 只记录在
批次结果中并跳过该批，随后继续清单中的后续批次；只有上述运行级阻断以及 SQLite、媒体持久化
一致性失败才会停止该平台总控。
通用修复 child 会按冻结目标集合和最终有效集合的差集写
`formal_validation.skipped_candidate_failures`；父摘要同步提供 `candidate_failure_count` 和最多 20 条
`candidate_failures_sample`。`repair_target_no_valid_output` 表示平台子进程没有产生可正式入库的目标记录，
`evidence_source=repair_target_output_difference` 表示不能从现有结构化产物可靠细分为详情或图片原因，
监督程序不得猜测更具体错误。微博子进程写出逐目标结果时（#235），失败项用其中的更细错误码和可选 `evidence`
（见 `docs/platforms/weibo.md`）；没有该记录的仍按上述两个值处理，同样不得猜测。
摘要状态 `completed_with_remaining` 表示本轮已有可验证进展但选中目标仍有残留，不表示库存清零；
继续运行同一平台，直到摘要同时满足 `status=completed`、`all_selected_targets_recovered=true` 和
`remaining_pending_count=0`。child 的 `repair_import_met=true` 只允许成功子集入库，不能代替
`completion_met=true` 或父摘要的完整完成条件。若一轮 `recovered_count=0`，父摘要使用
`post_detail_repair_no_progress` 并失败退出；先按候选失败样本排障，不做无限循环。只有 child 声称成功
入库但 SQLite 或媒体复验不一致时才使用 `post_detail_repair_persistence_not_verified`。

用户在复核有限重试证据后明确表示某些微博或知乎帖子“不再修复”时，保留原帖和真实详情状态，
把精确帖子登记到 `post_detail_repair_waivers`。登记前必须备份默认 SQLite，并在单一事务中保存原因、
`authorized_by=user`、授权时间及来源 repair run；不得改 `content_detail_status` 或借用 discovery 排除表。
后续自动选择和显式 `--post-id` 都把这些记录以 `post_detail_repair_waived` 拒绝。若本次范围全部已豁免，
摘要为 `no_actionable_repair_targets_all_waived` no-op；监督程序读取
`remaining_waived_pending_count` 与 `remaining_unwaived_pending_count`，不得把 waiver 数量解释为修复成功数。
撤销 waiver 需要用户重新明确指定精确平台帖子 ID，不能批量清空整表。

控制面产物位于（`run_id` 形如 `<platform>-<UTC 时间戳>`）：

- `outputs/post_detail_repair/<run_id>/run_summary.json`
- `data/runtime/post_detail_repair/<run_id>/execution_state.json`
- `data/backups/post_detail_repair/<run_id>/trippostcollect.sqlite`

通用历史修复可以随时暂停、之后重跑：

- 跑完当前批再停：另开一个终端执行下面的命令。它只写 `data/runtime/post_detail_repair/pause/<platform>.json`，不打开
  数据库。总控在派下一批之前读到请求就删除它并停止派批，已完成的批次照常核验，摘要 `status=paused`、退出码 0，
  `pause` 给出请求时间、停在哪一批之前和剩余行数；未派的行记为 `not_attempted`。
- 立刻停：Ctrl+C（SIGINT）或 SIGTERM，见上文。当前批不入库，旧行不变。
- 继续：再执行一次原命令，不需要恢复参数，已完成的行不会被重选。启动时会清除残留的暂停请求。
- 信号与 `throttle_wait` 优先于暂停；已派批次一条都没成功时仍按 `post_detail_repair_no_progress` 失败，不记为暂停。

```bash
source .venv/bin/activate
python scripts/repair_post_details.py \
  --platform weibo \
  --request-pause
```

三个独立平台进程可以并行访问平台。长期媒体晋升和 SQLite 导入仍使用项目全局跨进程锁，因此写入
阶段会自动串行；不得绕过该锁或手工改 execution state。小红书继续使用独立的
`scripts/repair_xhs_posts.py`，不能放入此入口。小红书修复入口使用 `--batch-size` 在同一个浏览器会话
内分批，批内逐个目标串行：在主页面直开保存的笔记链接，读取页面状态投影，翻图截获正文图并点击作者名
读取作者页（见 [`platforms/xhs.md`](platforms/xhs.md)）；候选的详情、作者或图片重试耗尽后写入 `repair_report` 并继续同批成功项及后续批次。
登录/验证码/频控/安全限制/浏览器整体失败仍停止整轮；SQLite 或媒体一致性门禁也不会因部分成功而
放宽。某个 child 全部候选失败且不存在上述运行级或持久化阻断时，父入口把失败清单作为已完成尝试
持久化到 `xhs_runs.report_json`，不会用非零父进程状态阻断后续修复任务；后续自动选取会跳过已有失败
记录并继续更深库存，操作人仍可用 `--post-id` 显式重试指定记录。

小红书既有记录修复允许一种平台原生完整形态：本轮 `note_detail` 已同时观察到非空 `title` 和至少一张
详情 `image_list` 正文图时，`desc` 为空不记为 `missing_content`。该例外只作用于 repair 模式，不把
标题复制成正文，也不放宽正式发现抓取的正文契约；标题、正文和图片都为空仍是内容缺失。

## 知乎历史回填

`scripts/repair_post_details.py` 的 `--dedupe-images` 和 `--admit-seen` 只接受 `--platform zhihu`；`--refresh-all` 接受知乎与微博（#213），三个开关两两不能同时使用。默认选择（两个开关都不加）仍只处理非 `detail_observed` 的行。写默认库前都要 `--confirm-default-db-repair`。非 dry-run 会先用与详情修复相同的 SQLite 一致性备份，写到 `data/backups/post_detail_repair/<run_id>/`。

建议顺序：先对两种模式分别 dry-run，确认计划后再去重，去重完成后再刷新。

### 离线图片去重

`--dedupe-images` 不访问平台、不启动浏览器。它对每条知乎帖子的 `image_role='content'` 行按与解析器相同的规则去重：同一 `v2-<32位十六进制>` 只留一张，优先级 `_r` > 无后缀 > `_1440w` > `_720w` > `_b`。解析不出 v2 哈希的 URL 原样保留。被淘汰的 `web_post_images` 行删除，保留行的 `image_index` 按原顺序从该帖原来的起始值重新连续编号，`post_images_count` 重算。`raw_sample_json` 不改，它仍是原始证据，与 #184 迁移一致。

被淘汰行的本地媒体文件只在没有任何其他 `web_post_images` 行仍引用同一 `local_path` 时，移动到 `data/backups/post_detail_repair/<run_id>/media/<原相对路径>`，不删除。整次改写在一个事务里。`--dry-run` 只写计划摘要，不写库、不移动文件。重复执行的变更数为 0。摘要 `outputs/post_detail_repair/<run_id>/run_summary.json` 给出前后行数、帖子数、每帖删除数分布和移动文件清单路径。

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

### 全量刷新

知乎 `--refresh-all` 选择 `json_type(raw_sample_json, '$.author_page_badges') IS NULL` 的记录，不论 `content_detail_status`；微博选择 `topic_relevant=1` 且 `raw_sample_json.author_json.weibo_verify` 缺键的记录，恢复条件见 `docs/platforms/weibo.md`；微博可加 `--keep-stored-images` 保留旧图文件、不重新下载（#213）。`post_detail_repair_waivers` 里的行仍以 `post_detail_repair_waived` 拒绝。`--post-id`、`--max-items`、批次、计划、执行状态、备份和中断处理与默认修复相同。

作者页读到之后，记录总会把 `author_page_badges` 写入 `raw_sample_json`；没有标识时是 `{}`。因此重跑会跳过已经刷新的行。作者页没读到的记录不合格，不会入库，原行保持不变。

恢复判定只认 `answer_detail` / `article_detail`。纯文字回答或文章没有正文图也算恢复。刷新模式还要求 `author_followers_source='author_page'`，并且 `author_page_badges` 键已经存在。当前详情路径不再产生 `search_content`，修复恢复不再把它当作受信任来源。

运行摘要逐行给出 `refreshed`、`candidate_failed`（原因沿用 child 的 `error_code`，例如详情实体缺失、作者页失败）、`batch_runtime_failed`、`not_attempted` 和 `rejected`（豁免等）。dry-run 里选中但尚未执行的行记为 `planned`。候选失败、整批运行级失败和未派发的行都保持原值，不删除。`candidate_failure_count` 只计真正逐条失败的行；摘要另给 `batch_runtime_failed_count` 和 `not_attempted_count`。

限速以“正式平台会话”为单位：每派发一批 child（默认 `--batch-size 20`）计 1 次，批内打开多少详情页、作者页都不另计；每 UTC 日会话数上限是 `daily_request_budget`（知乎 25），连续会话数达到 `max_requests_per_session`（知乎 10）后冷却 `cooldown_minutes`（知乎 120 分钟）。该行为对所有经限速门禁的 repair 平台相同，不限于知乎。

限速用尽时，child 在访问平台前被项目策略拒绝。总控读取 child 摘要里的拒绝事件（`policy_events` 中 `allowed` 为 false），停止后续批次。这一轮的状态是 `throttle_wait`，摘要写明原因、`cooldown_until` 和 `wait_seconds`。何时重跑按原因区分：`max_requests_per_session` 与其他站点冷却（`cooldown_active`，或验证码、频控写入的冷却原因）等到 `cooldown_until` 之后；`daily_request_budget_exhausted` 没有 `cooldown_until`，要等下一个 UTC 日（北京时间 08:00），`wait_seconds` 给出剩余秒数。被拒绝的那一批记为 `batch_runtime_failed`，还没派发的行记为 `not_attempted`。已入库的行保留。可以重跑后执行同一条 `--refresh-all` 命令，仍按 `author_page_badges` 为空重选这些行。整批 `runtime_failed`（例如浏览器上下文被关、`ERR_NETWORK_CHANGED`）也不把该批未恢复的行算成逐条 `candidate_failed`。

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

### 抖音只补缺

`--platform douyin --fill-missing`（#223）只填抖音历史行原来为空的作者主页链接、作者认证与详情状态，已有值不覆盖，
不下载正文图。选择、访问链、不可得口径与补写规则见 `docs/platforms/douyin.md`。限速、批次、备份、暂停与中断处理与
其他修复相同。

```bash
source .venv/bin/activate
python scripts/repair_post_details.py \
  --platform douyin \
  --fill-missing \
  --keyword 青岛旅游 \
  --batch-size 20 \
  --dry-run
```

正式运行把 `--dry-run` 换成 `--confirm-default-db-repair`。

### 按已见 ID 准入

`--admit-seen --admit-seen-job <job id>`（#209）从该知乎任务 seen 表里选出尚未入库、未被排除的回答 ID，按
`https://www.zhihu.com/answer/{id}` 直开并作为新行入库；它只用已经发现过的 ID，不扩大发现范围，也不写 seen、
排除表、checkpoint 或 discovery 事件。选择、落点核对、不可得口径和命令见 `docs/platforms/zhihu.md`。限速、批次、
备份、暂停和中断处理与全量刷新相同。不可得 ID（首页、文章页、404、换成别的回答）写入运行目录
`unavailable_ids.json`，不计失败；续跑可传给 `--exclude-post-ids-file`。全部目标不可得且没有其他失败时整轮
正常结束。

## 作者资料回填

`scripts/backfill_author_profiles.py` 回填作者资料，只接受小红书和知乎；抖音回填原先走 httpx，已随 #222 删除，页面取数版跟踪于 #223。小红书只填当前为 NULL 的作者列，不覆盖已有值，也不改粉丝、关注、昵称、正文、图片或 `published_at`。取不回的作者保留原行，不删除。写默认库前必须显式确认；程序在第一笔写入前建立 SQLite 一致性备份并记录 SHA-256。

小红书不访问平台：从该行 `raw_sample_json.creator_profile_json` 用与入库相同的 `creator_verified_fields` 计算 `author_verified` / `author_verified_text`。解析失败或投影为空的行保持不动，并记入报告。

知乎不访问平台：只把 #182 解析修复部署前入库（`created_at` 早于 `2026-11-14 00:00:00` UTC）、且 `author_following_count`、`author_json.following_count` 和 `raw_sample_json.following_count` 三处同为整数 0 的关注数改为 NULL / JSON null。三处不一致、某处已非 0，或 JSON 无法据此确认的行不改，并写入报告的 `anomalies`。已经是 NULL 的行不是目标。不改粉丝、昵称、正文和其他 JSON 键，也不在 `author_json` 里加修正标记。这是针对历史补零库存的一次性修正：截止时间之后入库的行，三处同为 0 只能来自平台给出的真实 0，一律只记入 `anomalies`，不自动改，所以重复运行不会改动真实值。

知乎机构号认证是另一条离线修正，用 `--org-identity` 单独打开，与上面的关注数修正互斥：一次命令只做其中一件。不带该开关时，知乎仍只做关注数修正；带上该开关时只改机构号认证，不改关注数，也不访问平台。选行要求 `author_page_badges.isOrg` 为 JSON 布尔 true（`json_type` 为 `true`；字符串 `"true"` 或缺失都不改）。命中的行写 `author_verified=1`，`author_verified_text` 为 `机构号` 或 `机构号、<原文字>`，并同步 `raw_sample_json` 的 `author_verified` 与 `verified_text`。已经是 `author_verified=1` 且文字以“机构号”开头的行跳过，重复执行变更为 0。

先 dry-run，确认目标数、样本和批次计划。dry-run 不访问平台、不备份、不写库：

```bash
source .venv/bin/activate
python scripts/backfill_author_profiles.py \
  --platform xhs \
  --dry-run
```

```bash
source .venv/bin/activate
python scripts/backfill_author_profiles.py \
  --platform zhihu \
  --dry-run
```

```bash
source .venv/bin/activate
python scripts/backfill_author_profiles.py \
  --platform zhihu \
  --org-identity \
  --dry-run
```

确认后写默认库。`--max-authors N` 只处理前 N 位作者，`0` 表示全部；`--author-id` 可重复，用于精确重试：

```bash
source .venv/bin/activate
python scripts/backfill_author_profiles.py \
  --platform xhs \
  --confirm-default-db-backfill
```

```bash
source .venv/bin/activate
python scripts/backfill_author_profiles.py \
  --platform zhihu \
  --confirm-default-db-backfill
```

```bash
source .venv/bin/activate
python scripts/backfill_author_profiles.py \
  --platform zhihu \
  --org-identity \
  --confirm-default-db-backfill
```

报告在 `outputs/author_profile_backfill/<run_id>/run_summary.json`（`run_id` 形如 `<platform>-<UTC 时间戳>`），执行状态在 `data/runtime/author_profile_backfill/<run_id>/execution_state.json`，备份在 `data/backups/author_profile_backfill/<run_id>/`。报告含目标作者数、成功数、只部分可得数、按原因计数的取不回数、改动行数、各列填充前后的非空数，以及取不回的作者 ID。知乎 `--org-identity` 的报告另有 `mode=org_identity` 和 `verification_distribution`：`author_verified` 的 1、0、null 计数，以及认证文字以“机构号”开头、其他文字或为空的计数，各给出回填前后。报告和日志不写头像或 Cookie。

## 自动恢复与检查

正常 workflow 不手工传页码、cursor 或摘要。runner 按 job/目标、查询指纹及小红书账号自动读取
checkpoint；B站先有限刷新顶部，再恢复深层前沿；抖音、知乎、微博与小红书每轮从首页全量扫描到平台结束标记，
checkpoint 的位置只作审计（抖音 #124，知乎 #185，微博 #211）。检查控制面时只看计数和坐标，不展开候选 ID 或长 JSON。

通用 checkpoint：

```bash
sqlite3 data/trippostcollect.sqlite \
  "SELECT job_id, platform_key, keyword, resume_page, resume_offset, resume_cursor, status, last_batch_complete, last_stop_reason, last_stop_detail, last_run_id, updated_at FROM crawl_discovery_checkpoints ORDER BY job_id;"
```

通用 seen 与人工排除：

```bash
sqlite3 data/trippostcollect.sqlite \
  "SELECT job_id, platform_key, query_fingerprint, COUNT(*) AS seen_candidates FROM crawl_discovery_seen_candidates GROUP BY job_id, platform_key, query_fingerprint ORDER BY job_id;"
sqlite3 data/trippostcollect.sqlite \
  "SELECT job_id, platform_key, platform_post_id, reason, authorized_run_id, authorized_at FROM crawl_discovery_candidate_exclusions ORDER BY authorized_at;"
```

小红书 checkpoint 与 seen：

```bash
sqlite3 data/trippostcollect.sqlite \
  "SELECT target_key, account_id, keyword, status, last_batch_complete, last_stop_reason, last_run_id, campaign_candidate_count, updated_at FROM xhs_discovery_checkpoints ORDER BY target_key, account_id;"
sqlite3 data/trippostcollect.sqlite \
  "SELECT target_key, account_id, query_fingerprint, COUNT(*) AS seen_candidates FROM xhs_discovery_seen_candidates GROUP BY target_key, account_id, query_fingerprint ORDER BY target_key, account_id;"
```

不重新同步配置地冻结一个任务，用于核对 runner 自动生成的恢复参数：

```bash
source .venv/bin/activate
python scripts/crawl_runner.py \
  --dry-run \
  --no-sync-config \
  --job-key <job_key>
```

核对规则：

- 抖音、知乎与微博任务的 child 命令不含 `--start-page`、`--top-refresh-max-pages` 与 `--discovery-source-exhausted`，
  冻结计划 `full_scan=true`、`resume_page=1`；checkpoint 为 `exhausted` 时下一轮仍从第 1 页全量扫描。
  对这三个平台的 job 显式传 `--start-page` 会被 runner 拒绝（#124、#185、#211）。
- B站首次执行从第 1 页开始且顶部刷新为 0；有 checkpoint 后才执行顶部刷新。
- `last_summary_path` 非空时，对应摘要及 JSONL 必须存在，否则冻结应失败。
- child 结束后，摘要中的前沿、SQLite checkpoint 和 `last_run_id` 必须一致。
- 未完成尾批不得推进；边界页允许下轮重取并依靠已知 ID 前置过滤。
- 本批内已记运行级失败时，共享累加器强制本批 `batch_complete=false`，恢复位置沿用失败页，
  即使失败的是本页最后一个候选，checkpoint 也不越过失败页（#133）。
- `--no-import` 不得写 checkpoint。

先列出精确租约；`list` 不公开 owner token，只显示其 SHA-256 供审计：

```bash
source .venv/bin/activate
python scripts/xhs_accounts.py list
```

从输出复制同一行的 `account_id`、`run_id` 和 `lease_id`，再执行：

```bash
source .venv/bin/activate
python scripts/xhs_accounts.py recover-orphan-lease \
  --account-id <account_id> \
  --run-id <run_id> \
  --lease-id <lease_id>
```

该入口取得每账号 `flock`，核对 lease owner 的 host/boot、PID、启动时间/token 和 PGID，再核对登记的
child/exporter 进程组以及 argv 中 `--user-data-dir` 精确等于该 run 临时 profile 的 Chrome；随后在
`BEGIN IMMEDIATE` 内再次核对并用 `account_id/run_id/lease_id/owner_token` 删除，rowcount 必须为 1。
不同 host、任一精确残留进程、PID 存在但启动身份不可读、错误身份、错误 owner 或并发漂移都会拒绝；
不得降级使用秒级 `ps lstart`、TTL 或 PID 文件推断死亡。

execution state 是否存在、是否含 `adaptive_search_stopped`、尾批和终态是否完整只写入审计，不再决定
能否释放账号互斥。即使 state 缺失或没有停止事件，只要旧 runner/child/exporter/本轮 Chrome 已被
精确证明全部死亡，也允许写 `orphan_lease_reconciled` 并只回收该租约。该动作不得补写 state、推进
checkpoint/cursor/seen/campaign、导入或删除旧 staging、写内容 SQLite，或改变账号状态。随后必须先用
同账号、同配置 dry-run，再由新正式轮重新全量扫描（未完成累计摘要照常续上）。

`--start-page`、`--resume-summary` 和 `--recovery-keyword` 只用于用户明确批准的人工恢复。优先修复
自动 checkpoint；不得删除数据库记录后猜页码续跑。平台 cursor 细节见对应平台文档。

### 小红书全量扫描升级（迁移 23）

升级到全量扫描版本前先备份数据库：确认没有运行中的 runner，`xhs_accounts.py list` 无活动租约，再执行：

```bash
mkdir -p data/backups/xhs_full_scan_migration
sqlite3 data/trippostcollect.sqlite \
  ".backup 'data/backups/xhs_full_scan_migration/trippostcollect-<日期>.sqlite'"
sqlite3 data/backups/xhs_full_scan_migration/trippostcollect-<日期>.sqlite \
  "PRAGMA integrity_check;"
```

首次打开数据库时迁移 23 删除 `xhs_discovery_checkpoints` 的 `resume_page`、`resume_search_id` 两列，行与
其余列原样保留。回退只能用备份覆盖并同时回到旧代码。

升级后首轮：

- 升级前不需要先跑完旧轮次；旧轮次的未完成累计不会续上。
- 查询指纹已并入目标排序与类型，首轮使用新指纹，dry-run 显示 `checkpoint_found=false`。
- 已入库笔记照常滑过；旧指纹 seen 中未入库的 ID（主题不相关、候选失败、视频）会重新判定一次。
- 旧的未完成累计随旧指纹放弃，相关笔记在新流程中经真实访问重新采集；未入库的旧 staging 产物留在
  原 run 目录，不导入、不晋升。
- 旧 checkpoint 与 seen 行保留作审计，新指纹不再读取。

## 一次性配置

新关键词、平台组合或顶部刷新调整使用 `config/one_off/` 的派生配置，不直接修改长期主配置。无进展
看门狗阈值是代码常量，不能通过派生配置调整。
派生文件必须保留主配置的 defaults 和全部长期 job；否则同步会禁用遗漏的任务。

1. 确认关键词属于青岛范围，记录目标 job 原值。
2. 校验 JSON：

   ```bash
   source .venv/bin/activate
   python -m json.tool \
     config/one_off/<task-config>.json \
     >/dev/null
   ```

3. 同步派生配置并冻结目标 job：

   ```bash
   source .venv/bin/activate
   python scripts/crawl_runner.py \
     --config config/one_off/<task-config>.json \
     --sync-only
   python scripts/crawl_runner.py \
     --config config/one_off/<task-config>.json \
     --dry-run \
     --no-sync-config \
     --job-key <job_key>
   ```

4. 正式轮使用完全相同的配置和 job，只移除 `--dry-run`。
5. 验收后执行主配置 `python scripts/crawl_runner.py --sync-only` 恢复长期调度范围。

派生配置从首次同步至验收完成不得修改，并作为该轮冻结证据保留；不要复用旧 one-off job key。

### 微博时间窗 job（#217）

需要微博单查询 50 页上限之外的结果时，在派生配置里为同一关键词配置一个或多个时间窗 job。每个 job 的
`params.time_window` 写一个左闭右开的区间，`target_url` 写成对应的时间窗搜索地址。格式与语义见
`docs/platforms/weibo.md`“时间窗模式”。

- 一个 job 只有一个窗口，不会自动拆分。摘要显示某个窗口 `page_cap_reached=true` 时，说明该窗口内仍有
  结果被上限截断；是否把它切细，另配新的 job，由操作人决定。
- 时间窗的 job 之间、与默认 job 之间的重复帖子，会在打开详情前按已入库 ID 滑过，不需要人工去重。
- 只有微博 job 能写 `time_window`，其他平台写了 runner 会拒绝。

## 登录

### 通用平台

```bash
source .venv/bin/activate
python scripts/login_warmup.py \
  --targets weibo zhihu bilibili douyin \
  --timeout-seconds 600
```

脚本使用各平台正式持久 profile，必要时等待人工登录，并在关闭、重开同一 profile 后复验。报告位于
`outputs/login_warmup/<run_id>/summary.json` 和 `summary.md`。它不抓内容或写内容表。

四个通用平台的持久 profile 位于 `data/runtime/platform_sessions/<platform>/profile`（`<platform>` 为
`bilibili`、`weibo`、`douyin`、`zhihu`）。B站、知乎的 Cookie 快照位于同级的
`data/runtime/platform_sessions/<platform>/trippostcollect_cookie_snapshot.json`，权限 `0600`；微博（#211）与抖音（#222）
只用页面取数，warmup 不写快照；位置只由
`trippostcollect.core.paths` 定义。新 profile 不存在时按首登流程创建空目录，需要人工登录。
快照另存登录 page 的 `navigator.userAgent`（`user_agent` 字段），供不开浏览器的请求（B站 repair）与浏览器
保持同一 UA；#127 前写出的快照没有该字段，B站 repair 遇到时停止并要求重跑 warmup。
warmup、抖音与微博 crawl 标准模式的持久 profile、B站行为会话共用同一套持久 context 启动配置
（`trippostcollect.runtime.browser_runtime.launch_profile_context`，#136）：显式开启沙箱（不带 `--no-sandbox`）、
`locale=zh-CN` 与 `timezone_id=Asia/Shanghai`、同一组启动参数和运行时环境，不传 UA 也不传代理；crawl 复用持久
context 自带的第一页，不另开空白页。只有 `headless` 与浏览器可执行文件路径按入口不同。通用平台持久 context 与
小红书一样不做设备模拟（#139）：不传 `viewport`，按原生窗口 1470×956（`NATIVE_WINDOW_SIZE`，即
`--window-size=1470,956`）启动，macOS 会把窗口收进屏幕可用区域；`screen`、DPR 与窗口尺寸由浏览器给出真实值，
行为证据 `runtime_fingerprint` 记录真实 screen 与 DPR。
知乎正式轮使用 CDP 时，外部 Chrome 以 `--accept-lang=zh-CN`、`TZ=Asia/Shanghai` 和同一原生窗口启动；
新建 context 及标准/回退持久模式也不做 viewport 设备模拟（#142）。`runtime_fingerprint` 另记录
`languages` 与 `timezone`，用于核对 CDP 实际环境，不能只凭进程参数判定一致。

`crawl_runner.py` 只读取上述 Cookie 快照，不在缺快照时另起浏览器读取 profile；知乎缺快照或缺 `d_c0`/`z_c0`
时任务直接失败，先运行本节 warmup 再重跑。微博（#211）与抖音（#222）不读取 Cookie 快照，持久 profile 是唯一登录态来源。
warmup 报告中的登录结果只保留状态码、`uid`、`name`（微博只记 `$CONFIG.uid` 是否存在且为真，抖音只记
`localStorage.HasUserLogin` 是否为 `"1"`）和清洗过的
错误码/错误名，不保存平台原始响应或页面状态原值。

微博（#211）只认桌面首页 `https://weibo.com/` 页面状态 `window.$CONFIG.uid` 存在且为真；未登录时把桌面
`passport.weibo.com/sso/signin` 登录页置前，人工完成登录后关闭重开 profile，再读一次首页 `$CONFIG.uid`。
Cookie 名称（如 `SUB`、`WBPSESS`）不能单独作为成功证据。正式抓取开始时同样读取首页 `$CONFIG.uid`，
未登录即以 `login_required` 停止，不在本轮登录。

B站只有页面内请求 `api.bilibili.com/x/web-interface/nav` 返回 `isLogin=true` 才成功；`SESSDATA`、
`DedeUserID` 只作标记，过期会话的 Cookie 仍会留在 profile 里，不能单独作为成功证据。正式抓取开始时
同样校验 nav，未登录即以 `login_required` 停止。

### 小红书

小红书不使用通用 warmup，也没有独立登录命令。逻辑账号槽位不保存平台身份；首次使用前必须显式
登记，runner 不会自动创建。完整流程见[小红书 Workflow](platforms/xhs.md)，这里只给出入口：

```bash
source .venv/bin/activate
python scripts/xhs_accounts.py ensure-slot \
  --account-id xhs-a01
python scripts/xhs_accounts.py list
python scripts/xhs_runner.py \
  --dry-run \
  --target-key qingdao_travel \
  --account-id xhs-a01
```

确认计划后，用相同账号、目标和互动参数移除 `--dry-run`。正式轮创建空临时 profile，并在唯一
Chrome/BrowserContext 内显示二维码供操作人登录；不得读取或保存跨轮 Cookie/storage state，不得在
轮次中途重启浏览器、自动换号、关闭验证页或手工修改账号级 checkpoint。

正式轮次安排在不用这台 Mac 的时段运行：只有开头扫码（以及偶发的人工验证）需要人在场。运行期间每打开一次
作者页，Chrome 都会抢走系统焦点，此时敲下的键会进入小红书页面或 runner 所在终端，所以运行期间不要在这台
Mac 上打字；不要最小化或全屏 Chrome 窗口。原因与实测见[小红书 Workflow](platforms/xhs.md)“标签页、网络与
人工验证”（#107）。

若正式轮以完整的 `platform_security_limit_300011` 终态停止，且精确租约释放审计和 SQLite
checkpoint 对账均通过，可启动 30 分钟定时续跑：

```bash
source .venv/bin/activate
python scripts/xhs_runner.py \
  --target-key qingdao_travel \
  --account-id xhs-a01 \
  --retry-on-300011
```

等待期间不占账号租约；到期后的每次尝试都是完整正式轮，取得新租约并创建空 profile 与新二维码，
不是在原轮次内重启浏览器。再次出现同样的完整 300011 时，从该轮结束再等 30 分钟，正式轮成功且
精确释放后停止。其他错误、终态/停止事件不完整、checkpoint
不一致或租约仍存在时立即停止，不自动换号、补状态或导入失败产物。`--retry-on-300011` 不得与
`--dry-run` 同用；重启同一命令会按 SQLite 最新终态的 `finished_at` 恢复计时。控制状态位于
`data/runtime/xhs/retry_states/`，相同 target/account 由控制器 `flock` 保证单实例。

二维码、手机确认、短信验证码、搜索 API 461/471 与作者页验证共享同一个单调 600 秒人工处理预算；
切换验证页面或验证类型不会重新计时。只有轮初纯未扫码状态下明确显示二维码过期，且连续两次确认
没有登录进展时，程序才可点击二维码组件内刷新控件；一旦观察到扫码、手机确认、短信或安全验证，
人工处理中状态即锁存，本轮禁止二维码组件刷新和整页 reload。程序不打开二维码截图或任何操作系统
图片预览窗口。

登录终态诊断优先读取 child 在异常离开前写出的 `xhs_runtime_terminal`，再读取当次 record 的
`failure_classification`；不得由 stderr 中偶然出现的“login/扫码”字样覆盖结构化终态。SMS 参数错误、
当日额度、SMS 频控、`300011`、`300012` 和人工预算耗尽分别保留精确 `stop_detail`，完整映射见
`docs/platforms/xhs.md`。只有仍停在普通登录/二维码状态且不存在更具体终态时才记为
`login_required`；只有 SQLite 终态事务或线性化提交真实失败时才记为 `terminal_commit_failed`。

可恢复的 API 或导航 transport 中断不会创建新会话、关闭浏览器或重新拉起 Chrome：
当前 Chrome、BrowserContext 和执行原操作的 Page 必须保持不变。从该操作首次可恢复失败起，
共用一份不因重试而重置的、固定 600 秒单调恢复预算，按 2、4、8……30 秒上限退避后重试原操作。
网络恢复后继续同一轮；预算耗尽则由 child 写
`network_recovery_timeout` 并保留最后安全 checkpoint。

父层只对新鲜、结构有效且来自已核验 exporter 进程的 `network_paused` transport 诊断
暂停无持久进展看门狗，再将该状态写入通过认证的 runtime status。暂停会冻结
中断前的剩余量，不会重置为完整时限。同一次连续断网的父层上限为 675 秒，只有明确
`online` 才结束该暂停段；陈旧、格式错误或非 transport 诊断既不获得看门狗时间，也不能
冒充恢复信号。child 首次写出 `network_recovery_timeout` 后，父层只给一次 20 秒终态写入和
进程收束时间；后续同类事件不延长这个窗口。

小红书人工等待（扫码登录、轮中登录恢复、前端验证、作者页验证、搜索就绪验证与连续性验证）期间，
无持久进展看门狗按同一方式暂停计时：child 在 behavior evidence 同目录写
`behavior_evidence.operator_wait.json`（`waiting` 每 30 秒刷新，结束写 `ended`），父层只对新鲜、结构
有效且来自已核验 exporter 的 `waiting` 冻结剩余量，明确 `ended` 才结束暂停段。阈值、启动宽限和进展
判定不变；600 秒人工预算耗尽时仍按人工预算耗尽错误失败。同一段连续人工等待的父层上限为 675 秒，
超过时以 `parent_operator_wait_timeout` 收束。

正文图片字节下载不使用上述 600 秒 API/导航恢复循环，仍按正式契约做候选级有限重试
（当前最多 3 次）。耗尽后记录 `image_download_retryable` 与 `candidate_skipped`，不得伪称曾等待 600 秒。

网络错误文本本身不证明 CDP 已死亡。只有生命周期监视确认 Chrome 进程退出
（`xhs_browser_process_exited`）、CDP browser 意外断开（`xhs_cdp_disconnected_unexpected`）或
BrowserContext 意外关闭（`xhs_browser_context_closed_unexpected`）时，才把对应的 CDP 死亡当作
终端证据。主 Page 自身确已关闭同样是终端错误；以上任一情况都失败当前轮次，不在轮内
重启或替换浏览器。

## 浏览器与行为证据

Chrome HOME、Crashpad 和缓存由 `src/trippostcollect/runtime/browser_runtime.py` 放在 `data/runtime/`，Chromium 使用 mock
keychain。浏览器失败需区分：

| 状态 | 含义 |
|---|---|
| `runtime_permission_error` | 运行目录或进程权限错误 |
| `browser_launch_failed` | Chrome/CDP 启动失败 |
| `browser_target_closed` | 已启动的主 Page 真实关闭，或确认 Chrome 进程退出、CDP browser 断开、BrowserContext 关闭；本轮不重启 |
| `network_paused` | 可恢复网络中断；同一页面内退避，浏览器保持运行 |
| `network_recovery_timeout` | 600 秒内未恢复；本轮失败并保留安全 checkpoint |
| `parent_network_pause_timeout` | 同一次连续 `network_paused` 达到 675 秒，父层收束失联 child |
| `parent_network_terminal_unwind_timeout` | child 首次报告网络恢复耗尽后，20 秒内未完成终态写入和收束 |
| `parent_operator_wait_timeout` | 同一段连续人工等待达到 675 秒，父层收束失联 child |
| `runtime_status_startup_timeout` / `runtime_status_stale` | 认证心跳未按监督窗口推进 |
| `no_progress_timeout` | 受监控证据连续 1200 秒（首次进展前另加 240 秒，网络暂停与人工等待期间不计时）无变化；中间层收束 worker，尾批不导入 |
| `login_required` | 平台明确要求登录 |
| `captcha_detected` | 平台安全验证或验证码 |

通用平台使用 `social_high_risk`，小红书使用 `xhs_guarded`。正常摘要至少要求
`behavior_validation.ok=true`，并包含事件、运行时指纹、可见阻断标记、截图和策略证据。验证码判断
使用可见页面状态，不扫描整页 HTML 中的隐藏脚本字符串；主文档的可见文字只认用户内容容器之外、不超过
40 字的短文本块（#253，`runtime/visible_text.py`），子 frame 仍读整段 body。小红书的标签页保护、人工验证等待和互动
证据细节只在其平台文档维护。监督进程不得在小红书内部搜索页就绪门禁完成前，仅因窗口仍在加载就
关闭浏览器；白屏先读取 behavior evidence 同目录的 `behavior_evidence.navigation.json`。正式启动会先
预热 `/explore`，搜索页面壳持续为空时只做一次同路由恢复，仍失败再由 runner 正常写摘要并释放租约。
搜索 API 的 461/471 人工验证页同时检查子 frame 可见文本；英文 `Requests too frequent`
按频控处理，不得因顶层 body 为空或验证标题消失而误判通过。

小红书父层不设置整轮墙钟超时；它只监督 child 写出的认证心跳。启动宽限为 120 秒，心跳陈旧阈值
为 60 秒，每 5 秒检查一次；长调度间隙只允许同一 sequence 一次 30 秒恢复宽限。网络暂停和最终摘要
写入期间也必须继续心跳，避免把仍健康的 child 误杀。child 运行期间新鲜心跳按 pool `lease_seconds`（TTL）续期
账号租约，child 结束后由父进程保活续期到精确释放，租约不依赖任务时长；心跳只证明进程身份仍在，抓取是否前进由中间层统一的 1200 秒无持久
进展看门狗判断。正常结束、可捕获异常和 SIGINT/SIGTERM 均须
在摘要中保留精确 child/exporter/Chrome 生命周期、临时 session 删除及租约释放证据；无法证明进程
消失或目录已删除时保留租约并明确延期清理。

## 结果检查

按以下顺序读取，前一层没有异常时不要展开下一层的大文件：

```text
runner run_summary.json
  -> execution state
  -> child summary.json
  -> image_manifest.jsonl 的计数与短样本
  -> SQLite 与 data/media
  -> 必要时 logs/*.log 最后 40 行
```

正式任务至少确认：

- 顶层任务为 `completed`，五个冻结阶段全部 `completed`；
- `source_exhausted_met=true`，并存在对应的 `adaptive_search_stopped(source_exhausted)`；
- `behavior_validation.ok`、行为和策略门禁通过；
- `processed_rows`、`inserted_rows`、`updated_rows` 分开报告，并与 SQLite 实际事务结果一致；
- 未使用 `--no-import`，`persistence_verified` 没有被诊断性 `skipped` 代替；
- `image_materialization.required/promotion_required/complete` 均为 true，失败数组和失败计数为空；
- manifest 身份、SHA 与计数已由 `artifacts_verified` 复验；
- SQLite 正文图片具有连续 index、项目相对路径、尺寸、MIME、SHA，文件位于 `data/media`；
- 本轮新 JSONL、摘要、child stdout/stderr 和活库不含已知头像键、经这些键证明的头像 URL 或头像
  关系；子进程输出若触发整段头像审计标记属于正确清除结果，但本轮日志诊断随之丢失：按标记中的 `tags`
  找到打印头像键或头像值的日志并修正，不改头像正则。只核对本轮产物与活库，不为日常验收
  宽泛扫描历史 `outputs/`、备份或冻结证据；
- 分页证据包含停止事件；只有批次事件而无停止事件时按运行失败处理。

固定 URL 页面任务成功只代表该页面证据完成，不代表平台批量来源耗尽。页面证据执行器只记录图片
请求聚合计数，不保存任意图片响应 URL 或响应体；截图仍是整页证据附件，不拆分为图片关系。

### 常见失败分流

| 信号 | 动作 |
|---|---|
| `candidate_skipped` | 核对范围、错误码、尝试次数、seen 和安全前沿；该帖不应入库或计数 |
| `image_download_retryable` | 核对 manifest 尝试次数与平台日志尾部；整帖跳过后继续候选 |
| `missing_image_manifest` / count mismatch | 停止入库，核对 artifact 与平台 store，禁止手工补 manifest |
| identity / metadata / hash mismatch | 视为代码或产物错误，保留证据并重跑整帖 |
| path escape / file missing | 检查路径、symlink、清理程序和 staging 完整性 |
| non-raster / decode / too-large / source-unavailable | 保留终态错误并跳过候选，不改后缀或伪造成功 |
| HTTP 401/403、429、验证码、封禁 | 运行级阻断；保留前沿，不写候选 seen |
| `network_timeout` + `stop_detail` 含 `network_unreachable` | B站的浏览器外请求重试用尽后仍是传输层失败（DNS、连接、超时、重置）：网络整体故障，与候选无关；运行级失败，不写 `candidate_skipped` 与 seen，900 秒后重试。先恢复本机网络或代理，不清理候选记忆；正文图片下载不在此列 |
| `sqlite_import_failed` | 确认整批数据库和本轮新媒体已回滚，checkpoint/seen/campaign 未推进 |
| `persistence_verified` 失败 | 不 finalize；从摘要身份逐帖核对 SQLite 与文件 |
| `source_exhaustion_not_persisted` | 子摘要未给出运行级阻断，正式门禁按 `formal_validation.stop_reason` 未满足；按该停止原因排查 |
| `runtime_failed` + `reason=operator_interrupt` | worker 被操作人 Ctrl+C（SIGINT）或中间层收到操作人 SIGTERM；不计失败次数，直接重跑 |

runner 对通用结构化 job 的分类读取子进程 `summary.json`（最近一条平台记录的 `failure_classification`、
`runtime_blocker`、`formal_validation` 与 `import_completion_met`），子进程 stdout 只有终态信封，不单独决定分类。
登录失效、验证码和策略阻断因此记为 `login_required`、`captcha_detected`、`policy_blocked`，不再被记成来源未耗尽。

稳定错误码、优先级、重试和媒体事务的完整定义分别见[正式契约](formal-crawl-contract.md)与
[数据持久化](data-persistence.md)。
