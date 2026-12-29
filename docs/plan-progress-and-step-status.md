# 规划：诚实的进度/耗时展示 + 「当前步骤 / 卡在哪一步」实时显示

- 阶段：阶段 1（只读调研 + 技术规划），**本阶段未修改任何业务源码、未重启/停止任何进程**
- 目标执行者：DeepSeek 4.1 Flash（阶段 2 落地）
- 调研机器：`C:\Users\demo`（Windows 11，UTC+8），实测时间 2026-12-25 凌晨
- 硬约束：**低 CPU / 低内存**、保留全部现有关键功能、**采集路径永远只读本地**
- 摘要兜底原则（主人 2026-12-25 纠偏）：**不把「0 Token」当死红线**。优先用本地状态/数据库轻量节流只读把步骤与卡点精准提取出来；
  只有当本地原始信息**难以直接看懂**（长工具输入 / 复杂日志）时，才允许**按需、强冷却、结果缓存、异步不阻塞**的轻量摘要兜底（详见 §4.5，**默认关闭**）

---

## 0. 结论摘要（TL;DR）

1. **进度不准的根因不是"算错了"，而是"算的东西本身没有信息量"**：`eta.evaluate_task_eta()` 的第二层（本地画像）用
   `百分比 = 已耗时 / 类别 EMA 总时长`（钳制到 3~95）纯时间线性插值，与真实工作量**零相关**；类别只有 5 个（`CATEGORY_BASELINES`），
   靠标题关键词分类；超时后钉死在 `95% · 收尾/验收中`。这直接产生「虚高到 95% 干等」「乱跳」「预计剩余不准」三大观感问题。
   → **改造方向：默认不再展示推算百分比与倒计时**，改为「真实已耗时 + 明确阶段/步骤标签 + 仅在样本充足时给历史分位区间参考」。
2. **「当前步骤」的数据源本机已经现成，且是 agent 无关的**：`agent-session-domain.db` 的 `journal_items` 里
   `kind='tool-call'` 行的 `payload_json.body` 统一包含 `{kind, callId, name, input, state, output?, exitCode?, durationMs?}`
   （已实测 opencode / codex / antigravity / dsh 四种 provider 结构一致）。当前 `collector.stage_from_journal_row()`
   **只取了 `name`，丢弃了 `input` / `state` / 时间戳**，所以只能显示"读取文件"这种笼统文案，也无法给出步骤耗时。
3. **opencode.db 是可选增强源，不是必需源**：Orca session → OpenCode session 的映射已经存在
   （`agent_session_records.adopted_native_id`，实测本机 worker 会话 → `ses_d56aba645ffe8hQRazuaevzTLQ`）。
   但 `journal_items` 已能覆盖步骤语义，**opencode.db（490 MB）只在 journal 缺步骤时低频兜底**，避免大库扫描。
4. **卡点标注必须与现有"真卡顿探活"解耦**：新增「步骤级静默（默认 150s 预警 / 300s 判定卡住）」只改文案与徽标，
   **不改动** `is_stalled` / `stall_kind` / 探活（Prober）语义，避免破坏 `test_stall_detection.py` / `test_retry_stall_alert.py` / `test_prober.py`。
5. **「0 Token」不是死红线，但更不是常态**：本地只读精准提取是主路径（覆盖本机实测 100% 的 tool-call 场景）；
   仅当「步骤级已卡住 **且** 本地信息看不懂」时，才启用**按需 + 强冷却（10 分钟/任务、2 分钟/全局、6 次/小时）+ 结果缓存 + 异步不阻塞**
   的轻量摘要兜底（§4.5），**默认关闭**，且摘要只回答「在做什么 / 卡在哪一步」，**绝不用于进度百分比或剩余时间预测**。

---

## 1. 现状排查与根因诊断

### 1.1 数据流与关键文件/函数

```
Collector.collect()                     collector.py:870
 ├─ _collect_items()                    bot-items.sqlite  → items / needs_you
 ├─ _collect_workers()                  orchestration.db → worker_dispatches ⋈ dispatch_contexts ⋈ tasks
 ├─ _collect_dispatch_activity()        orchestration.db → completed/updated/progress_updated 时间戳
 ├─ _collect_session_info()             agent-session-domain.db → journal_items（stage / last_progress / retry）
 ├─ _collect_chat_activity()            agent-session-domain.db → journal_provider_activity / journal_chat_state
 ├─ _collect_live_work_ids()            agent-session-domain.db → live_work=1 的后台会话
 ├─ _read_progress_entries()            %LOCALAPPDATA%\orca-progress-tray\progress\*.json（Layer 1）
 └─ _assemble()                         collector.py:2831 起
      ├─ 卡片构造（items / workers / live sessions / progress files）
      ├─ 「Stall / waiting annotation」   collector.py:3396-3516
      ├─ apply_eta(task, now, profile)   collector.py:3519-3523  → eta.py:685
      └─ _fold_waiting_delegation_shadows()  幽灵/影子折叠
Snapshot → tray_app.PollerThread(3s 活跃 / 9s 空闲 + mtime 跳过) → FloatingPanel._paint_card()
```

UI 侧：

| 位置 | 文件:行 | 说明 |
|---|---|---|
| 卡片绘制（5 行布局） | `floating_window.py:1452 _paint_card` | 行1 标题+计时(1516)；行2 Bot 芯片+执行器徽标+状态/百分比(1590)；行3 ETA 行+探活/去处理按钮(1752)；行4 进度条(1860)；行5 阶段/工具摘要(1866) |
| 卡片几何 | `floating_window.py:53-70` | `PANEL_WIDTH=368`、`CARD_H=107`、`CARD_GAP=8`、`MAX_HEIGHT=560` |
| 阶段文案剥离 | `floating_window.py:477 _display_stage` | 用字符串前缀剥离 `LEGACY_STALL_PREFIX` / `stall_summary`，**脆弱** |
| 每秒时钟重算 ETA | `floating_window.py:446 _eta_display` → `eta.evaluate_task_eta(task, now, snapshot_time=refreshed_at)` | 前端每秒重算，不查库 |
| 待拍板（Needs you） | `floating_window.py:2095 _paint_footer` + `models.Snapshot.needs_you_tooltip` (374) | 归属 Bot + 标题 + `#number` |
| 头部胶囊 / 托盘提示 | `models.Snapshot.header_pill_text`(343)、`eta.build_tray_tooltip`(765) | 后者会把不靠谱 ETA 扩散到托盘 tooltip |
| 轮询节流 | `tray_app.py:27-28` `POLL_INTERVAL_ACTIVE_SEC=3.0` / `IDLE=9.0`，`source_fingerprint()` mtime 跳过 | 已有节流骨架可复用 |

### 1.2 进度 / ETA 不准的根因（编号 R1–R10）

| # | 根因 | 证据（文件:行） | 观感后果 |
|---|---|---|---|
| **R1** | 第二层「估算」百分比是**纯时间线性插值**：`est_percent = clamp(elapsed/total*100, 3, 95)` | `eta.py:674-682`（普通）、`eta.py:660-669`（验收） | 进度与真实工作量无关：干活慢的看起来很快，快完成的看起来没动 |
| **R2** | `total` 来自 **5 个粗粒度类别**的 EMA 基线，分类靠标题关键词 | `eta.py:29-35 CATEGORY_BASELINES`、`eta.py:146 classify_task`、`eta.py:433 record_completion` | 同类任务耗时方差极大（实测本机 15 分钟的调研任务与 2 分钟的脚本任务都可能落进 `code_dev`） |
| **R3** | 超时后**钉死 95%**：`overrun` 分支返回 `95.0` + `"95% · 收尾/验收中（已超预估 N 分钟）"` | `eta.py:681-682`、`eta.py:252 format_overrun_text` | **虚高到 95% 干等**（可挂 10~40 分钟），且百分比完全不动 |
| **R4** | `total` 会在任务生命周期内**变化**：EMA 被新完工样本改写、标题/Bot 变化导致 `task_category` 改变、`is_reviewing` 切换到 105s 基线 | `eta.py:685-717 apply_eta`、`eta.py:651-657`、`collector.py:3520` | 同一任务两次刷新间百分比**跳变/倒退** |
| **R5** | 进入 stalled 后百分比**回落**为 `task.percent`（只有 progress.json 才有，通常为 None） | `eta.py:575-585` | 卡住瞬间百分比消失 / 跳变 |
| **R6** | 第一层「实测」用单点线性外推 `remaining = elapsed*(100-p)/p`；且 `format_eta` 分钟取整（<45s → "不足 1 分钟"，45~89s → "约 1 分钟"） | `eta.py:613-617`、`eta.py:191-219` | p 小时剩余时间误差爆炸；**最后 1 分钟长时间不动** |
| **R7** | 两种时间基准混用：measured 分支用 `snapshot_time` 漂移，estimated 分支直接用 `now` 重算 `elapsed`；`task.eta_seconds` 每轮被 `apply_eta` 覆写 | `eta.py:563`、`eta.py:609-615`、`eta.py:708` | 前后端不同步，偶发倒计时"回弹" |
| **R8** | `apply_eta` 仅在 `running_estimate` 为真时取 `total`，否则把 `estimated_total_seconds` 置 None；UI 端拿不到 total 就退回 `indeterminate` | `eta.py:691-716`、`eta.py:641-647` | 模式在 `estimated` / `indeterminate` 之间抖动 |
| **R9** | 返工/验收把 `round_started_at` 重置，`elapsed` 归零 | `models.py:222-229`、`collector.py:3046-3052` | 进度从 95% 掉回 3%（视觉倒退） |
| **R10** | 同一件事被**四处同时表达**：状态文字、百分比、ETA 行、进度条；任一数据源抖动都会放大 | `floating_window.py:1709-1750 / 1752-1817 / 1860-1864` | 整体"乱跳" |

补充：`eta.tooltip_eta_segment()`（`eta.py:725`）会把这些数字扩散到 Win32 托盘 tooltip（127 字符），放大误导面。

### 1.3 现有「当前步骤」能力与缺口（S1–S7）

现有能力：`TaskItem.stage`（`models.py:59`）+ `collector.stage_from_journal_row()`（`collector.py:531`）+
`TOOL_SUMMARIES`（`collector.py:43-76`）+ `_collect_session_info()`（`collector.py:2366`，取 `journal_items` 最近 12 行）。

| # | 缺口 | 证据 |
|---|---|---|
| **S1** | 只映射工具**名**，丢弃 `input`（命令 / 文件路径 / 检索词） | `collector.py:554-556` 只读 `body.name` |
| **S2** | 忽略 `body.state` / `lifecycle_state`：**已完成**的工具仍被当成"当前步骤" | `collector.py:554-556`；实测 `journal_items` 中 `kind='tool-call'` 同时存在 `state=running` 与 `state=completed` |
| **S3** | 没有步骤开始时间 → 无法显示"该步骤已持续 X" | `_collect_session_info` 只汇总 `latest_progress`，不返回每行时间 |
| **S4** | `ORDER BY sequence DESC LIMIT 12` **无 epoch 过滤**，实测触发 `USE TEMP B-TREE FOR ORDER BY`；且未过滤 `hidden=0` / `root=1` | `collector.py:2397-2401`；实测 EXPLAIN 见 §2.3 |
| **S5** | 卡点只有**整卡级** 8/10 分钟静默（`SILENT_PROGRESS_THRESHOLD_SEC=480` / `STALL_THRESHOLD_SEC=600`），无法指出"卡在哪一步" | `collector.py:28-37`、`collector.py:3433-3516` |
| **S6** | `assignee_orca_session_id` 为 NULL 的 worker（终端型 worker）没有任何步骤来源 | `collector.py:2990-2991 worker_session()` 直接返回 None |
| **S7** | stage 文案被 stall 前缀**字符串拼接**，UI 再做**字符串剥离** | `collector.py:3423-3427 / 3474-3482`、`floating_window.py:477-497` |

### 1.4 本机运行态观察（只读，供执行阶段注意）

- 当前有**两个** `-m orca_progress_tray` 的 `pythonw.exe` 进程同时存在：
  `PID 12136`（`C:\workspace\orca-progress-tray\.venv\Scripts\pythonw.exe`）与
  `PID 12812`（`C:\Users\demo\AppData\Roaming\uv\python\cpython-3.12-...\pythonw.exe`）。
  执行阶段热更新前**必须先确认哪个进程持有托盘图标**（`single_instance.py` 已有单实例机制），避免"改了没生效"。
- 本阶段**未**停止/重启任何进程。

---

## 2. 数据源映射与轻量只读 SQL 设计

### 2.1 实测 schema（全部为本机真实读取结果）

| 库 | 大小 | journal | 关键表 |
|---|---|---|---|
| `C:\Users\demo\.local\share\opencode\opencode.db` | 490,962,944 B | WAL | `session_v2`、`session_message`、`session_part`、`event`、`job` |
| `C:\Users\demo\AppData\Roaming\orca\agent-session-domain.db` | 437,190,656 B | WAL | `agent_session_records`、`journal_items`、`journal_chat_state`、`journal_provider_activity`、`journal_events` |
| `C:\Users\demo\AppData\Roaming\orca\orchestration.db` | 14,880,768 B | WAL | `dispatch_contexts`、`worker_dispatches`、`worker_presence`、`worker_dock_facts`、`worker_terminal_resources`、`worker_terminal_archives`、`messages`、`tasks` |
| `C:\Users\demo\AppData\Roaming\orca\bot-items.sqlite` | 1,609,728 B | WAL | `items`、`item_links`、`item_events` |

**`agent_session_records`**（映射枢纽）
```
session_id TEXT PRIMARY KEY            -- 裸 Orca session UUID（实测 '7442e1f5-da47-4ac1-9f38-dfc70c64c2c6'）
record_json TEXT NOT NULL              -- {schemaVersion, sessionId, provider, location, options, lease,
                                       --  providerHandleChain[{linkId, handle{transport,agent,nativeId,sessionId?,threadId?}, origin, mintedAtFence, observedAt}], ...}
adopted_native_id TEXT GENERATED ALWAYS AS (
  CASE WHEN json_valid(record_json) THEN COALESCE(
    json_extract(record_json,'$.providerHandleChain[#-1].handle.nativeId'),
    json_extract(record_json,'$.providerHandleChain[#-1].handle.sessionId'),
    json_extract(record_json,'$.providerHandleChain[#-1].handle.threadId')) END) VIRTUAL
```
实测：`provider` 取值出现 `opencode` / `codex` / `antigravity` / `dsh`；OpenCode 会话的 `adopted_native_id` = `ses_d56aba645ffe8hQRazuaevzTLQ`。

**`journal_items`**（步骤主数据源；PK `(session_id, epoch, item_id)`）
```
session_id, epoch, item_id, ordinal, revision, sequence, sequence_index, owner_fence,
execution_owner, hidden, root, subagent_row, subagent_group_key, turn_marker,
kind, message_role, assistant_prose, turn_id, provider_turn_id, codex_thread_id, codex_turn_id,
lifecycle_state, live_work, context_window, prompt, command_entry, turn_completed_at,
payload_json, wire_json, detail_json, outline_source_json, placement_json, ...
```
实测 `kind` 分布（本机会话）：`tool-call` 42 / `message` 20 / `turn` 1（另有 `diff`、`status`、`approval`、`question`）。
**单个 15 分钟会话仅 63 行 `journal_items` / 336 行 `journal_events`** → 单会话查询极廉价。

`payload_json.body`（tool-call，**四种 provider 结构一致**）：
```json
{"kind":"tool-call","callId":"call_...","name":"shell",
 "input":{"command":"...","cwd":"C:\\Users\\demo"},
 "state":"running",                      // running | completed | error
 "output":{...},"exitCode":0,"durationMs":1234}
```
`placement_json` = `{"itemId":..., "revision":3, "sequence":189, "observedAt":1798137389592, "turnScope":{...}}`
→ **`observedAt` 是毫秒 epoch**（用现有 `ms_to_seconds()` 转换）。

**关键索引（实测 `sqlite_master`）**
```
journal_items_visible_position  (session_id, epoch, sequence, sequence_index, ordinal) WHERE hidden=0
journal_items_status_tool       (session_id, epoch, sequence, sequence_index, ordinal) WHERE hidden=0 AND root=1 AND kind IN ('tool-call','diff')
journal_items_kind              (session_id, epoch, kind, ordinal) WHERE hidden=0
journal_items_ordinal           (session_id, epoch, ordinal)
journal_items_unsettled         (session_id, epoch, ordinal, item_id) WHERE hidden=0 AND (lifecycle_state IN ('running','pending') OR live_work=1)
journal_items_user_message      (session_id, epoch, ordinal) WHERE hidden=0 AND kind='message' AND message_role='user'
```
`journal_chat_state`：PK `(session_id)`，含 `epoch`、`last_sequence`、`last_activity_at`（ms）、`derived_turn_item_id`。
`journal_provider_activity`：PK `(session_id, epoch, fence)`，含 `last_activity_at`（ms）。

**`opencode.db`**（可选增强源）
```
session_v2(id PK, project_id, parent_id, directory, title, agent, model, version, metadata,
           time_created, time_updated, time_busy, time_idle, idle_outcome,
           time_compacting, time_suspended, resume_attempts, ...)
session_message(id PK, session_id, type, seq, time_created, time_updated, data JSON)
session_part(message_id, session_id, ordinal, type, call_id, time_created, time_updated, data JSON,
             PRIMARY KEY(message_id, ordinal))
索引：session_message_session_time_created_id_idx (session_id, time_created, id)
      session_part_session_message_idx           (session_id, message_id, ordinal)
```
实测 `session_part.type` ∈ `{tool, reasoning, text}`；`type='tool'` 的 `data`：
```json
{"type":"tool","id":"call_...","name":"shell",
 "state":{"status":"running|completed|streaming","input":{...},"metadata":{}},
 "time":{"created":1798137404524,"ran":1798137405142}}
```
实测 `session_message.data` = `{"time":{"created","firstToken","streamed","completed"},"agent":"build","model":{...},"finish":"tool-calls","tokens":{...}}`
→ `firstToken` 缺失 = **正在等待模型首 token**（"等待模型响应"的精确信号）。

**`orchestration.db` 相关列（实测本机 worker）**
```
dispatch_contexts: id, task_id, status('dispatched'), assignee_orca_session_id, creator_orca_session_id,
                   origin_ref('bot-item:<uid>'), depth, dispatched_at(TEXT UTC), completed_at,
                   progress_note, progress_updated_at, last_heartbeat_at, follow_up_of_dispatch_id
worker_dispatches: dispatch_id, state('ready'), stage('input_accepted'), worktree_id,
                   agent_terminal_handle, start_options(JSON: agent / launch.effective.model), effects
worker_presence:   dispatch_id, presence('working'|'resting'|'prompt'|'gone'), generation, fence, report, updated_at
worker_dock_facts: dispatch_id, source, home, state, changed_at, model, reason
worker_terminal_resources: id, origin_dispatch_id, owner_dispatch_id, terminal_handle, pane_key,
                   process_incarnation, endpoint_id, ownership_state, release_state, resume_session(JSON)
worker_terminal_archives:  dispatch_id, resource_id, kind('transcript_pin'|'terminal_tail'|'structured_journal'),
                   content, created_at
```
**实测结论（务必遵守）**
- `dispatch_contexts.dispatched_at` 等 TEXT 时间戳是 **UTC**（`datetime('now')`），本机 UTC+8 → 必须走现有 `parse_timestamp()`（`collector.py:185`，已按 UTC 解析）。
- `worker_presence.fence` 形如 `turn:2:seq:956`，但同一会话 `journal_items.sequence` 最大值仅 189~373、`journal_chat_state.last_sequence=336` → **fence 里的 seq 不是 journal sequence，禁止用于步骤映射**。
- `worker_presence.updated_at` 在本机等于 `dispatched_at`（未持续刷新）→ **不可作为活跃度信号**，仅 `presence` 字段可参考。
- `attempt_observation_facts` 在本机结构化 worker 上**为空表**（0 行）→ 不作为主数据源。
- `dispatch_contexts.progress_note` 是 worker 自报进度（本机实测样例：`Retrying the model API: OpenCode hit a temporary problem and is retrying. Retry 2. WebSocket closed with code 1006`）→ 很好的**降级文案**。

### 2.2 映射链（精确）

```
运行中的 Worker（orchestration.db）
  worker_dispatches.dispatch_id
    └─ dispatch_contexts.assignee_orca_session_id   （裸 UUID；本机实测 = 7442e1f5-...）
         ├─ agent-session-domain.db
         │    ├─ journal_chat_state.session_id      → epoch / last_sequence / last_activity_at
         │    ├─ journal_items(session_id, epoch)   → 当前步骤（主源）
         │    └─ agent_session_records.session_id   → provider + adopted_native_id
         └─ opencode.db（仅 provider='opencode' 且 journal 缺步骤时）
              session_v2.id = adopted_native_id → session_message → session_part
运行中的 Bot Item（bot-items.sqlite）
  items.uid ─ item_links(kind='dispatch', ref=<dispatch_id>) ─ dispatch_contexts.origin_ref='bot-item:<uid>'
    └─ 同上（走 worker 的 assignee_orca_session_id）
无 worker 的后台会话：_collect_live_work_ids() 给出的 session_id 直接走 journal
```

**缺失映射时的优雅降级**（必须实现，顺序固定）：
1. `journal_items` 最近一条 `tool-call`（`state=running` 优先）→ 精确步骤
2. `journal_items` 最近一条 `message`（`reasoning` / `assistant_prose=1` / 有 blocks）→ "模型思考中 / 正在输出回复"
3. `journal_items` 最近一条 `status`（retry / usage limit / 429）→ 复用现有 `parse_retry_status()`
4. `journal_chat_state.last_activity_at` 与 `last_sequence` 未推进 → "等待模型响应"
5. `dispatch_contexts.progress_note`（worker 自报）→ 直接作为步骤文案
6. `worker_dispatches.state='starting'` → "正在启动 / 排队中"
7. `opencode.db` `session_part`（仅 OpenCode，限频）→ 兜底精确步骤
8. `worker_terminal_archives(kind='terminal_tail')`（终端型 worker）→ 尾部文本摘要
9. 都没有 → 通用文案 `执行中…` + 已耗时，**绝不编造**

### 2.3 精确 SQL（均为本机实测 EXPLAIN 通过）

> 统一连接方式（复用并收紧现有 `_connect_ro()`，`collector.py:745`）：
> ```python
> sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0.5)  # 保持 0.5s；不设 isolation_level，不执行任何 PRAGMA 写操作
> ```
> 打开后立刻 `conn.execute("PRAGMA query_only=ON")`（双保险），`finally: conn.close()`。

**Q0 — 会话状态（1 行，PK 命中）**
```sql
SELECT epoch, last_sequence, last_activity_at
FROM journal_chat_state WHERE session_id = ?;
```
实测计划：`SEARCH journal_chat_state USING INDEX sqlite_autoindex_journal_chat_state_1 (session_id=?)`

**Q1 — 最近可见行（步骤主查询，索引有序、无临时排序）**
```sql
SELECT sequence, sequence_index, ordinal, item_id, kind, message_role, assistant_prose,
       lifecycle_state, live_work, revision, turn_id, payload_json, placement_json
FROM journal_items INDEXED BY journal_items_visible_position
WHERE session_id = ? AND epoch = ? AND hidden = 0
ORDER BY sequence DESC, sequence_index DESC, ordinal DESC
LIMIT 8;
```
实测计划：`SEARCH journal_items USING INDEX journal_items_visible_position (session_id=? AND epoch=?)`（**无 TEMP B-TREE**）
> 对比：现有 `collector.py:2397` 的 `WHERE session_id=? ORDER BY sequence DESC LIMIT 12` 实测为
> `SEARCH ... USING INDEX journal_items_ordinal (session_id=?)` + `USE TEMP B-TREE FOR ORDER BY` → 本次改造顺带修掉。

**Q2 — 最近工具行（只要工具/diff，索引有序）**
```sql
SELECT sequence, ordinal, item_id, kind, lifecycle_state, revision, payload_json, placement_json
FROM journal_items INDEXED BY journal_items_status_tool
WHERE session_id = ? AND epoch = ? AND hidden = 0 AND root = 1 AND kind IN ('tool-call','diff')
ORDER BY sequence DESC, sequence_index DESC, ordinal DESC
LIMIT 3;
```
实测计划：`SEARCH journal_items USING INDEX journal_items_status_tool (session_id=? AND epoch=?)`
实测返回（本机会话）：`seq=373 kind=tool-call life=running name=shell state=running` / `seq=372 kind=diff` / `seq=369 kind=tool-call life=completed name=edit`

**Q3 — provider 活跃时间（PK 命中）**
```sql
SELECT MAX(last_activity_at) FROM journal_provider_activity WHERE session_id = ?;
```
（现有 `_collect_chat_activity()` 已有，保留）

**Q4 — dispatch 侧补充（PK 命中）**
```sql
SELECT dc.progress_note, dc.progress_updated_at, dc.last_heartbeat_at, dc.status,
       wd.state, wd.stage, wd.start_options, wd.updated_at
FROM dispatch_contexts dc LEFT JOIN worker_dispatches wd ON wd.dispatch_id = dc.id
WHERE dc.id = ?;
```
（`dispatch_contexts.id` / `worker_dispatches.dispatch_id` 均为 PK）

**Q5 — OpenCode 兜底（限频，见 §2.4）**
```sql
-- 5a 会话态
SELECT id, time_busy, time_idle, idle_outcome, time_compacting, time_suspended, time_updated
FROM session_v2 WHERE id = ?;                        -- PK
-- 5b 最近消息（覆盖索引，无排序）
SELECT id, type, seq, time_created, time_updated, data
FROM session_message WHERE session_id = ?
ORDER BY time_created DESC, id DESC LIMIT 3;
-- 实测计划：SEARCH session_message USING COVERING INDEX session_message_session_time_created_id_idx (session_id=?)
-- 5c 该消息的 parts
SELECT ordinal, type, call_id, time_created, time_updated, data
FROM session_part WHERE session_id = ? AND message_id = ?
ORDER BY ordinal DESC LIMIT 6;
-- 实测计划：SEARCH session_part USING INDEX session_part_session_message_idx (session_id=? AND message_id=?)
```

### 2.4 节流 / 缓存策略（低 CPU / 低内存）

1. **只在有活跃运行时才查 journal**：`Snapshot.running_count > 0` 或存在活跃 worker 时才执行 Q0–Q2；空闲轮（9s）完全不碰 journal。
2. **每会话每轮最多 1 次 Q0 + 1 次 Q1**（Q2 仅当 Q1 结果需要工具细节时执行），单轮单会话 SQL ≤ 3 条、`LIMIT ≤ 8`。
3. **sequence 水位缓存**：进程内 `dict[session_id] -> (epoch, last_sequence, cached_step)`。
   若 Q0 返回的 `(epoch, last_sequence)` 与上次相同 → **整段跳过 Q1/Q2**，直接复用缓存步骤（此时只需把"步骤已持续时长"按墙钟推进）。
4. **opencode.db 硬限频**：`opencode.db` 每会话**最短 15 秒**一次，且仅在「journal 无 tool-call 且 last_sequence 未推进」时触发；单次 ≤ 3 条 SQL、`LIMIT ≤ 6`。全局每分钟 ≤ 4 次。
5. **禁止**：`SELECT *`、无 `WHERE session_id` 的全表扫描、`COUNT(*)`、跨大表 JOIN、`PRAGMA optimize/vacuum/wal_checkpoint`、任何写操作。
6. **只读超时**：连接 `timeout=0.5s`；任何 `sqlite3.Error` / `OperationalError`（含 `INDEXED BY` 索引不存在）→ 记入 `Snapshot.errors`，**保留上一轮步骤并置 `step_stale=True`**，绝不抛给 UI。
7. **列/索引探测**：`tests/conftest.py` 的假 `journal_items` **没有** `epoch / hidden / root / lifecycle_state / sequence_index / ordinal / revision` 列。
   实现必须先 `PRAGMA table_info(journal_items)` 探测，缺列则自动降级到「无 epoch / 无 INDEXED BY / 无 hidden 过滤」的旧式查询；`INDEXED BY` 必须包在 `try/except sqlite3.OperationalError` 里并回退普通查询。
8. **内存**：缓存字典上限 64 个会话（LRU），每条步骤只保留截断后的字符串（≤ 120 字符），不缓存原始 `payload_json`。
9. **摘要兜底不在采集路径内**：`Collector.collect()` 永远只读本地、**永远不调用任何模型、永远不等待摘要**；
   摘要由独立后台线程按 §4.5 的五重闸门（开关 + 已卡住 + 本地看不懂 + 冷却 + 每小时预算）触发，结果写缓存，采集与 UI 都不阻塞。

---

## 3. 稳健进度与耗时展示改造方案

### 3.1 设计原则（诚实优先）

- **默认不显示推算百分比，不显示倒计时。**
- **永远显示真实已耗时**（本轮 + 返工时的累计）。
- **只在样本充足时给"历史同类区间"参考**，且明确标注是"历史参考"而非预测。
- **绝不倒退、绝不虚高**：显示值单调不降；不设 95% 封顶这类"假终点"。
- 保留 `progress/*.json` 的**实测**百分比（这是唯一有真实信息量的百分比），但加单调护栏。

### 3.2 新数据模型字段（`models.TaskItem` 增补，全部带默认值，向后兼容）

```python
# --- 诚实进度（替换/弱化 progress_percent 的语义）---
progress_mode: str = "indeterminate"        # 现有枚举扩展：
                                            # measured | reference | elapsed_only | overrun_soft | stalled | waiting | indeterminate
progress_percent: Optional[float] = None    # 仅 measured 时非空；reference/elapsed_only 恒为 None
percent_high_water: float = 0.0             # 单调护栏水位（由 collector 维护）
ref_low_seconds: Optional[float] = None     # 历史 p25
ref_mid_seconds: Optional[float] = None     # 历史 p50
ref_high_seconds: Optional[float] = None    # 历史 p75
ref_sample_count: int = 0
ref_source: str = ""                        # "profile:<category>" | ""

# --- 当前步骤 / 卡点（新增）---
step_kind: str = ""          # tool | model | queue | retry | blocked | note | unknown
step_state: str = ""         # running | awaiting_model | queued | retrying | waiting_human | done | unknown
step_label: str = ""         # 大白话短文案，≤ 28 字符，如 "正在执行命令：pytest"
step_detail: str = ""        # 完整命令/路径，仅 tooltip，≤ 200 字符
step_tool: str = ""          # 原始工具名，如 "shell"
step_started_at: float = 0.0 # 该步骤开始时间（Unix 秒）
step_observed_at: float = 0.0# 最近一次观测到该步骤推进的时间
step_source: str = ""        # journal | opencode | progress_note | terminal_tail | none
step_stale: bool = False     # 本轮查询失败/跳过，沿用上一轮
step_silent_seconds: float = 0.0  # 该步骤静默时长（供 UI 每秒推进）
step_stuck_level: str = ""   # "" | "warn" | "stuck"
```

> `TaskItem.stage` **保留**（其他代码与测试依赖），但**不再承载 stall 前缀拼接**；
> UI 第 5 行改用 `step_label`，`stage` 仅作为旧字段兼容与 tooltip 兜底。

### 3.3 计算规则

**A. 耗时（永远真实）**
- `elapsed_seconds(now)` = `now - round_started_at`（现有，保留）
- `total_elapsed_seconds(now)` = `now - total_started_at`（现有，保留）
- 返工时 `round_index` 递增，UI 显式标注「第 N 轮 · 返工」，**不再**让百分比"倒退"（因为默认不显示推算百分比）。

**B. 进度模式判定（优先级从高到低）**
1. `task.status == COMPLETED` → `measured`，`percent=100`，文案 `已完成`
2. `task.is_stalled`（现有语义不变）→ `stalled`，**不显示百分比**
3. `task.status == WAITING` → `waiting`，文案 `等待中 · 暂不估算`
4. 存在 `progress/*.json` 的 `percent`（Layer 1 实测）→ `measured`
   - 单调护栏：`shown = min(new_percent, high_water)`；单次刷新增幅上限 `+15pt`，超限则**不更新**并记 `errors`（防跳变）
   - `progress_eta_seconds` 存在时：仅当 `0 < remaining ≤ 600s` 才显示倒计时；否则只显示 `实测 N%`
5. 无实测 → `reference`（当 `ref_sample_count ≥ 8`）或 `elapsed_only`
   - **`reference` / `elapsed_only` 一律 `progress_percent = None`**，进度条改为「无刻度流光条」（表示"在跑"，不表示"完成了多少"）
6. 严禁任何 `95% 封顶`、`overrun` 钉死逻辑；`overrun` 模式**删除**（或降级为 `elapsed_only` + 文案「已超过历史中位 X 分钟」）

**C. 历史参考区间（`eta.DurationProfileStore` v3）**
- 存储结构升级（**保留 v2 字段以兼容旧读取**）：
  ```json
  {"version": 3, "alpha": 0.3,
   "categories": {"code_dev": {"ema_seconds": 512.0, "sample_count": 37,
                              "baseline_seconds": 540.0,
                              "samples": [180.0, 240.0, ...]}},   // 环形缓冲，最多 200 个
   "seen_ids": [...]}
  ```
- `version < 3` → 与现有 v1→v2 一样**重置重建**（`eta.py:353-365` 已有先例）
- 统计：`p25/p50/p75 = percentile(samples, 25/50/75)`；`ref_sample_count = len(samples)`
- **样本过滤**：保留 `MIN_VALID_DURATION=15` / `MAX_VALID_DURATION=14400`；
  **移除** `record_completion()` 里的 `[0.25x, 3x]` EMA clamp（`eta.py:464`，它会扭曲分位数），改用 winsorize（截到样本 5%/95% 分位）
- 置信门槛：`ref_sample_count < 8` → 不显示任何区间（`elapsed_only`）
- 区间展示**只增不减**：`ref_mid` 变化时 UI 文案用"约"字样，且不随时间抖动（每 60s 最多重算一次）

**D. 边界条件**
| 情况 | 处理 |
|---|---|
| `round_started_at <= 0` | 只显示 `--:--`，不显示任何参考区间 |
| 未来时间戳（时钟回拨） | `elapsed = max(0, …)`，并记 `errors` |
| `ref_*` 缺失 / 样本 < 8 | `elapsed_only`，文案只显示已耗时 + 阶段 |
| 任务类别中途改变 | **锁死首次分类**（`task_category` 首次写入后不再改），避免参考区间抖动 |
| 同一任务多轮 | 参考区间按**单轮**样本；累计耗时单独显示 |
| progress.json 百分比倒退 | 护栏拦截，显示高水位值 |

### 3.4 UI 文案格式（精确模板）

| 模式 | 第 3 行（替代现 ETA 行） | 右上状态（第 2 行） | 进度条 |
|---|---|---|---|
| `measured` | `实测 62% · 预计还需约 3 分钟`（仅 remaining ≤ 10 分钟时）<br>否则 `实测 62%` | `62%` | 确定刻度条 |
| `reference` | `已用 12:40 · 历史同类约 8~35 分钟（中位 18 分）` | `执行中` | 无刻度流光条 |
| `elapsed_only` | `已用 12:40 · 样本不足，暂不估算` | `执行中` | 无刻度流光条 |
| `stalled`（现有） | 保持 `stall_summary` / `LOST_TEXT` 不变 | `疑似卡住` / `重试卡住` / `疑似失联` | 现有告警样式不变 |
| `waiting` | `等待中 · 暂不估算剩余时间` | `等待中` | 灰色静止条 |
| `completed` | `已完成` | `已完成` | 满条 |

托盘 tooltip（`eta.build_tray_tooltip`，127 字符内）：
`Orca 进度：2 运行中｜1 项卡在「执行命令 pytest」（4 分）｜6 待拍板`
（**移除** `tooltip_eta_segment()` 的百分比/倒计时段）

---

## 4. 「当前步骤 / 卡在哪一步」解析与 UI 方案

### 4.1 工具名 → 大白话映射表

基于本机实测工具名分布（`shell` 237 / `write` 59 / `read` 56 / `execute` 31 / `grep` 5 / `write_file` 4 / `edit` 3 / `edit_file` 3 / `read_file` 1 / `skill` 1）+ OpenCode 常见工具：

| 工具名（大小写不敏感；先查全名，再取 `__` 尾段） | `step_kind` | `step_label` 模板 | `step_detail` |
|---|---|---|---|
| `shell` `bash` `exec` `run` `terminal` `pwsh` `powershell` `execute` | tool | `正在执行命令：{cmd40}` | 完整 command（+ cwd） |
| `read` `read_file` `view` `cat` | tool | `正在读取文件：{basename}` | 完整 path |
| `write` `write_file` `create_file` | tool | `正在写入文件：{basename}` | 完整 path |
| `edit` `edit_file` `apply_patch` `str_replace` `patch` `replace` | tool | `正在修改文件：{basename}` | 完整 path |
| `grep` `search` `glob` `find` `codesearch` | tool | `正在检索：{pattern24}` | pattern + path |
| `webfetch` `websearch` `web_search` `fetch` | tool | `正在联网检索：{host}` | url |
| `task` `subagent` `agent` | tool | `正在派生子任务` | 描述 |
| `todowrite` `todo_write` | tool | `正在更新任务清单` | — |
| `skill` | tool | `正在加载技能：{name}` | — |
| `question` `ask` | blocked | `等待你回答` | 问题原文 |
| 未知工具 | tool | `正在调用工具：{name24}` | — |

`input` 字段解析优先级（实测四种 provider 一致）：`command` → `path` / `filePath` / `file_path` → `pattern` → `url` → `description`。
命令截断规则：取首个 `;`/`&&`/`|` 之前的部分，去掉前导 `& "…"` 包装，`≤ 40` 字符，超出加 `…`。

**非工具步骤文案**

| 判定 | `step_kind` / `step_state` | `step_label` |
|---|---|---|
| 最近一条是 `message` + `message_role='reasoning'` | model / awaiting_model | `模型思考中…` |
| 最近一条是 `message` + `assistant_prose=1` 或有文本 blocks | model / awaiting_model | `正在输出回复…` |
| 最近一条 tool-call `state='completed'` 且其后无新行 | model / awaiting_model | `等待模型响应` |
| `journal_items.kind='status'` 命中 retry（复用 `parse_retry_status()`） | retry / retrying | `模型 API 重试中（第 N 次）` |
| `kind='approval'` / `kind='question'` 且 `lifecycle_state='pending'` | blocked / waiting_human | `等待你确认` |
| `worker_dispatches.state='starting'` | queue / queued | `正在启动 / 排队中` |
| `dispatch_contexts.progress_note` 兜底 | note / running | 原文截断 28 字符 |
| 无任何来源 | unknown / unknown | `执行中…` |

### 4.2 步骤状态与持续时长计算

- `step_started_at` = 该 `journal_items` 行的 `placement_json.observedAt`（ms → 秒，走 `ms_to_seconds()`）。
- `step_silent_seconds` =
  - `step_state == running`：`now - step_started_at`（工具在跑，正常增长）
  - `step_state == awaiting_model`：`now - 最近一条"有产出"行的 observedAt`
- **"有进展"判定（用于区分正常长命令 vs 真卡住）**：
  以 `(epoch, last_sequence, 目标行 revision)` 为进展指纹；指纹变化 → `step_observed_at = now`、静默归零。
  `journal_chat_state.last_sequence` 增长即视为"会话在推进"（实测该值随每条 journal_events 递增）。
- **步骤持续时长**展示：`step_started_at` 起的墙钟时长，格式复用 `models.format_elapsed()`（`MM:SS` / `1h 12m`）。

### 4.3 静默卡点阈值（可配置，写入 `local_state_dir()/settings.json`）

| 级别 | 默认阈值 | 触发条件 | 视觉 |
|---|---|---|---|
| 正常 | `< 150s` | — | 灰色步骤行 |
| **warn** | `≥ 150s`（2.5 分钟） | 步骤静默 ≥ 150s 且指纹未变 | 步骤行文字转琥珀 `#FCD34D`，前缀 `⏳` |
| **stuck** | `≥ 300s`（5 分钟）；`awaiting_model` ≥ 180s | 同上 | 左侧琥珀竖条（复用现有 `AMBER`）+ 文案 `卡在：<step_label>（已 X 分）` |

**长命令白名单（阈值 ×3，避免误报）**：命令包含 `pytest` `npm i` `pnpm i` `yarn` `pip install` `cargo build` `dotnet build` `msbuild` `ffmpeg` `davinci` `render` `export` `导出` `渲染` `转码` `压缩`。
**不豁免**：命令含 `sleep` `wait` `tail -f`（这些恰恰是卡住的高发区）。
**明确不改动**：`STALL_THRESHOLD_SEC=600`、`SILENT_PROGRESS_THRESHOLD_SEC=480`、`RETRY_STALL_MIN_SECONDS=60` 与 Prober 全部语义。
步骤级卡点**只**影响 `step_stuck_level` 与文案，**不**写 `is_stalled`、**不**触发探活、**不**改变 `Snapshot.tray_state`。

### 4.4 UI 排版变动（`floating_window.py`）

卡片高度 `CARD_H: 107 → 123`（+16px，新增第 6 行），其余几何不变；`MAX_HEIGHT=560` 保持。

```
Row1  y+7   标题 ····························· 本轮计时 MM:SS   （不变）
Row2  y+30  [Bot 芯片] [执行器徽标] [第 N 轮] ········ 状态文字   （不变；百分比仅 measured 时出现）
Row3  y+55  ● 已用 12:40 · 历史同类约 8~35 分钟（中位 18 分）     （原 ETA 行，改为诚实文案）
Row4  y+76  进度条（measured=刻度条；其余=无刻度流光条）           （不变）
Row5  y+85  阶段摘要（保留 _display_stage 兼容旧 stage）          （不变）
Row6  y+103 步骤行：▶ 正在执行命令：pytest          ···· 02:13     （新增）
              卡住时：⚠ 卡在：正在执行命令：pytest（已 4 分）  ← 琥珀
```

- 步骤行字体：`ui_font(11.0, Medium)`；正常 `TEXT_MUTED`、warn `AMBER_TEXT`、stuck `AMBER` + `QFont.Weight.DemiBold`
- 右侧步骤计时：`mono_font(10.5)`，右对齐，`TEXT_DIM`（stuck 时 `AMBER`）
- 截断：`step_label` 用 `QFontMetricsF.elidedText(..., ElideRight, inner_w - 计时宽 - 8)`；完整内容进 tooltip
- Tooltip（`floating_window._tooltip_at`）新增：
  ```
  当前步骤：正在执行命令：pytest
  完整命令：pytest -q tests/ -x
  步骤开始：02:13 前
  来源：journal（opencode）
  ```
- 紧凑模式（`_paint_compact`）**不变**；托盘 tooltip 增加 `卡在 N 项` 计数（仅计数，不展开）。
- `_display_stage()` 保留，但**移除**对 `LEGACY_STALL_PREFIX` 的字符串剥离依赖（新代码不再拼接该前缀；旧数据仍兼容）。

### 4.5 难懂原始信息的轻量摘要兜底（可选 · 默认关闭 · 强冷却 + 缓存）

> **原则（主人 2026-12-25 纠偏）**：不把「0 Token」当死红线。本地只读精准提取是主路径（本机实测已覆盖 100% 的 tool-call 场景）；
> 只有当本地原始信息**难以直接看懂**时，才允许一个**按需、强冷却、结果缓存、异步不阻塞**的轻量摘要兜底，
> 用来把长工具输入 / 复杂日志提炼成「卡在哪一步」的大白话。硬约束仍是：**省 CPU/内存、进度靠谱、一眼看清卡在哪一步、绝不高频调用、绝不阻塞 UI**。

**五重闸门（必须同时满足，缺一不触发）**

| 闸门 | 条件 | 默认值 |
|---|---|---|
| ① 全局开关 | 环境变量 `ORCA_STEP_SUMMARY=1` **且**托盘菜单「步骤摘要兜底」已勾选 | **关** |
| ② 真的卡住了 | `step_stuck_level != ""`（warn 或 stuck）—— 正常运行的步骤**永不**触发 | — |
| ③ 本地看不懂 | `step_kind == 'unknown'`，或命令 > 200 字符 / 含多行脚本 / 工具名未知 / `terminal_tail` 不可读 | — |
| ④ 冷却 | 该任务距上次摘要 ≥ **10 分钟**，且全局距上次任何摘要 ≥ **2 分钟** | 10min / 2min |
| ⑤ 预算 | 全局 **≤ 6 次 / 小时**（可配），超限直接降级为本地文案 | 6/h |

**输入（严格截断 + 脱敏，避免大 prompt / 大内存）**
- 只喂：`step_tool`、截断到 **1500 字符** 的 `input`（或 `output.head`）、`step_detail`、最近 3 条工具名。
- **不喂**：完整 `payload_json`、完整文件内容、任何与路径无关的内容。
- **发送前正则脱敏**：`sk-` / `Bearer ` / `ghp_` / `xoxb-` / 长 hex / 长 base64 → `[REDACTED]`。

**输出（结构化、极短、可丢弃）**
```json
{"step_label": "正在跑 pytest 全量测试", "stuck_hint": "卡在 tests/test_eta.py 第 3 个用例", "confidence": 0.8}
```
- `step_label` ≤ 28 字符、`stuck_hint` ≤ 40 字符；**`confidence < 0.5` 直接丢弃**，用本地文案。
- 解析失败 / 非 JSON / 超长 → 丢弃，**绝不把模型原文塞进 UI**。

**执行方式（绝不影响采集与 UI）**
- 独立后台线程（复用 `tray_app` 现有 QThread 模式），**不在 `Collector.collect()` 内**；`collect()` 永远只读本地、永远不等待摘要。
- 单次超时 **8 秒**；超时 / 失败 / 异常 → 静默降级，`step_source` 保持本地值，`step_summary_state='failed'`。
- 结果写 `local_state_dir()/step_summary_cache.json`（原子写，LRU ≤ 200 条，TTL 30 分钟），
  键 = `sha1(session_id + step_tool + normalized_input[:200])`；**缓存命中不再调用**。
- 模型选择：用**最小最快**的已配置模型（如 `deepseek-flash` 级别），单次输入 ≤ 1500 字符、输出 ≤ 120 token。
- **禁止**：把摘要用于**进度百分比**或**剩余时间预测** —— 摘要只回答「现在在做什么 / 卡在哪一步」，不回答「还要多久」。

**TaskItem 增补字段**
```python
step_summary: str = ""          # 摘要后的 step_label 覆盖值（≤ 28 字符）
step_summary_hint: str = ""     # 卡点提示（≤ 40 字符），仅 stuck 时显示
step_summary_state: str = ""    # "" | fresh | cached | skipped | failed
step_summary_at: float = 0.0    # 摘要生成时间
```
UI 显示优先级：`step_summary or step_label`；tooltip 追加 `来源：轻量摘要（缓存/新生成）`，
并**始终保留**本地 `step_label` 作为对照（方便主人判断摘要是否靠谱）。

**为什么这样设计**：触发面被「开关 + 已卡住 + 本地看不懂 + 冷却 + 每小时预算」五重闸门压到极小（正常任务 0 次调用）；
缓存 + 冷却 + 每小时上限让成本与 CPU/内存可控（单次内存峰值 < 2 MB，无长驻进程）；
异步 + 8s 超时 + 全路径降级保证 3s 轮询与 UI 永不卡顿。

---

## 5. 精确改动文件清单与自动化测试验收标准

### 5.1 改动文件清单（阶段 2 执行）

| 文件 | 改动点 |
|---|---|
| **`src/orca_progress_tray/steps.py`**（**新增**） | 纯函数模块：`TOOL_LABEL_MAP`、`parse_step_from_journal_row(kind, message_role, assistant_prose, lifecycle_state, payload_json, placement_json) -> StepInfo`、`truncate_command()`、`basename()`、`is_long_running_command()`、`classify_stuck_level(silent_seconds, step_state, command, cfg)`。**禁止** import Qt / sqlite3，保持可单测 |
| **`src/orca_progress_tray/models.py`** | `TaskItem` 增补 §3.2 字段（全部带默认值）；`__post_init__` 增补：`percent_high_water` 单调护栏、`step_*` 归一化（`step_silent_seconds>=0`）；`Snapshot.header_pill_text` 增加「卡在 N 项」；`snapshot_signature` 自动覆盖新字段（已基于 `fields()`） |
| **`src/orca_progress_tray/eta.py`** | ① `evaluate_task_eta()` 删除 `overrun` 95% 封顶分支与 estimated 百分比，改为 `reference` / `elapsed_only`；② `DurationProfileStore` 升级 v3（samples 环形缓冲 + p25/p50/p75，移除 0.25x~3x clamp，改 winsorize）；③ `tooltip_eta_segment()` 移除百分比/倒计时；④ `build_tray_tooltip()` 增加卡点计数；⑤ 新增 `format_reference_text(elapsed, low, mid, high, n)` |
| **`src/orca_progress_tray/collector.py`** | ① 新增 `_collect_step_info(conn, session_id)`（Q0/Q1/Q2 + 列探测 + `INDEXED BY` try/except + 缓存 + 降级链）；② `_collect_session_info()` 改用 Q1（epoch 过滤 + `hidden=0` + 索引有序），返回 `SessionInfo.step`；③ `stage_from_journal_row()` 保留但内部改为调用 `steps.parse_step_from_journal_row()`；④ `_assemble()` 停止拼接 stall 前缀到 `task.stage`，改为写 `step_*` / `step_stuck_level`；⑤ 新增 `_collect_dispatch_step_fallback()`（progress_note / worker_dispatches.state / terminal_tail）；⑥ 新增可选 `_collect_opencode_step()`（Q5，限频 15s/session，provider 来自 `agent_session_records`）；⑦ `Collector.__init__` 增 `opencode_db` 参数（默认 `~/.local/share/opencode/opencode.db`，不存在则禁用） |
| **`src/orca_progress_tray/floating_window.py`** | `CARD_H=123`；`_paint_card()` 新增 Row6 步骤行 + 步骤计时 + 卡住样式；`_visual_eta_text()` 适配新模式；`_tooltip_at()` 增加步骤 tooltip；`_has_flow_bars()` 适配（`reference`/`elapsed_only` 需流光） |
| **`src/orca_progress_tray/summarizer.py`**（**新增**） | 按需轻量摘要兜底（§4.5）：`should_summarize(task, cfg, now, state)`（五重闸门）、`build_prompt(step)`（1500 字符截断 + 正则脱敏）、`parse_summary(text)`（JSON 校验 + 长度 + `confidence ≥ 0.5`）、`SummaryCache`（原子 JSON、LRU 200、TTL 30 分钟）、`redact(text)`。**禁止** import Qt；模型调用通过可注入的 `Callable[[str, float], str]`（超时秒数），测试一律用假实现 |
| **`src/orca_progress_tray/tray_app.py`** | ① 无需改轮询间隔；`format_snapshot_summary()` 日志里加 `step_label` / `step_stuck_level` 便于验收；② 新增 `SummaryWorker(QThread)`（8s 超时、失败降级、结果回写 `SummaryCache`），菜单加「步骤摘要兜底」勾选项（默认关）；**`collect()` 路径不变** |
| **`src/orca_progress_tray/paths.py`** | 无改动（复用 `local_state_dir()`） |
| **`tests/conftest.py`** | ① `journal_items` 建表补 `epoch / hidden / root / lifecycle_state / sequence_index / ordinal / revision / turn_id` 列；② `journal_chat_state` 补 `epoch / last_sequence`；③ 新增 `add_agent_session_record(session_id, provider, native_id)`、`add_opencode_db(...)` 夹具；④ `tool_call_payload()` 保持兼容（新增 `state` / `input` 参数） |
| **`tests/test_steps.py`**（**新增**） | 见 §5.2 |
| **`tests/test_honest_progress.py`**（**新增**） | 见 §5.2 |
| **`tests/test_step_stuck.py`**（**新增**） | 见 §5.2 |
| **`tests/test_step_sources.py`**（**新增**） | 见 §5.2 |
| **`tests/test_step_summary.py`**（**新增**） | 见 §5.2 |
| **`README.md`** | 增补「进度展示规则」「当前步骤/卡点」说明与配置项（含 `ORCA_STEP_SUMMARY` 默认关闭的说明） |

### 5.2 必须覆盖的 pytest 用例

**`tests/test_steps.py`（纯函数，无 DB）**
1. 每种工具名 → `step_label` 精确匹配（shell/read/write/edit/grep/webfetch/task/todowrite/skill/question/未知）
2. 命令截断：`;` `&&` `|` 切分、`& "…"` 包装剥离、40 字符上限 + `…`
3. `input` 优先级：command > path > pattern > url > description
4. Windows / POSIX 路径 basename 正确
5. `state='completed'` 的 tool-call **不得**被判定为 running 步骤
6. `message_role='reasoning'` / `assistant_prose=1` / 空 blocks 的文案分支
7. 缺失 / 非法 JSON / `placement_json` 缺 `observedAt` → 不抛异常，返回 `step_source='none'`
8. `is_long_running_command()` 白名单命中/未命中；`sleep`/`tail -f` 明确不豁免

**`tests/test_honest_progress.py`**
1. 无 progress.json 的运行任务 → `progress_percent is None` 且 `progress_mode in ('reference','elapsed_only')`
2. 样本数 < 8 → `elapsed_only`，`ref_*` 全为 None
3. 样本数 ≥ 8 → `reference`，p25 ≤ p50 ≤ p75，且**不出现**任何百分比字符串
4. **不存在 95% 封顶**：elapsed 远超 total 时不返回 `overrun` / 95
5. 单调护栏：percent 从 80 → 60 → 显示仍为 80；80 → 99（单步 +19）→ 被拦截并记 error
6. progress.json `eta_seconds` > 600 → 不显示倒计时文案
7. 类别锁死：标题中途变化不改变 `task_category` / `ref_*`
8. 返工（`round_index` 2）→ `total_elapsed` 继续增长，`round_elapsed` 归零，**无倒退百分比**
9. `build_tray_tooltip()` 不含 `%` 与「约剩」
10. v2 profile 文件 → 升级为 v3 并重置（沿用现有重置语义）

**`tests/test_step_stuck.py`**
1. 步骤静默 149s → `step_stuck_level == ""`；150s → `"warn"`；300s → `"stuck"`
2. `awaiting_model` 180s → `"stuck"`
3. 白名单命令（pytest）阈值 ×3：400s 仍为 `""`
4. `last_sequence` 增长 → 静默归零，不升级
5. **回归护栏**：步骤级 stuck **不**设置 `is_stalled`、**不**改变 `Snapshot.tray_state`、**不**触发 Prober（`probe_count == 0`）
6. 现有 8/10 分钟整卡 silent stall 行为**逐字不变**（复用 `tests/test_stall_detection.py` 断言）

**`tests/test_step_sources.py`（用 `fake_orca` 夹具）**
1. `assignee_orca_session_id` 有值 → `step_source == 'journal'`
2. `assignee_orca_session_id` 为 NULL + `progress_note` 有值 → `step_source == 'progress_note'`
3. `worker_dispatches.state='starting'` → `step_state == 'queued'`
4. journal 无 tool-call、provider=opencode、opencode.db 有 running part → `step_source == 'opencode'`
5. `opencode.db` 不存在 → 禁用，不报错，`step_source` 落到 `none`
6. **缺列降级**：`journal_items` 无 `epoch/hidden/root` 列（构造旧 schema）→ 不抛异常，走旧式查询
7. **索引缺失降级**：删除 `journal_items_visible_position` → `INDEXED BY` 失败后回退普通查询
8. **缓存命中**：连续两轮 `last_sequence` 不变 → 第二轮不执行 Q1/Q2（用 `sqlite3.Connection.set_trace_callback` 或 monkeypatch 计数断言 SQL 条数）

**`tests/test_step_summary.py`（假 summarizer，无真实网络）**
1. 默认配置（`ORCA_STEP_SUMMARY` 未设）→ 任何任务**零**调用
2. 开关开 + 步骤正常（`step_stuck_level == ""`）→ 零调用
3. 开关开 + stuck + `step_kind == 'unknown'` → 调用 1 次，`step_summary_state == 'fresh'`
4. 冷却：同一任务 10 分钟内第二次评估 → 零新增调用
5. 全局预算：伪造时钟推进，1 小时内第 7 次 → 拒绝调用，`step_summary_state == 'skipped'`
6. 缓存命中：同 `sha1` 键第二次 → 零调用，`step_summary_state == 'cached'`
7. 脱敏：`sk-xxx` / `Bearer yyy` / `ghp_zzz` / 长 base64 在 prompt 中全部变成 `[REDACTED]`
8. 输入截断：超长命令在 prompt 中 ≤ 1500 字符
9. 解析：`confidence=0.3` → 丢弃；非 JSON / 超长 `step_label` → 丢弃；合法输出 → 写入 `step_summary`
10. 摘要**不得**影响进度：开启摘要前后 `progress_percent` / `progress_mode` / `ref_*` 完全一致
11. 失败/超时：假 summarizer 抛异常 / 超时 → `step_summary_state == 'failed'`，`step_label` 保持本地值，`collect()` 耗时不变

**性能 / 预算验收（`tests/test_runtime_efficiency.py` 扩展）**
1. 单轮 `collect()` 在 3 个活跃 worker 下 SQL 总数 ≤ 30，journal 查询 ≤ 3 条/会话
2. `opencode.db` 查询间隔 ≥ 15s（用注入时钟断言）
3. 空闲快照（`running_count == 0`）**零** journal 查询
4. `read_duration_ms` 在 fake DB 上 < 50ms（真实库人工验证 < 300ms）
5. **只读证明**：所有连接串含 `mode=ro`；对真实库路径执行写语句必须抛 `sqlite3.OperationalError`
6. **默认零外部调用**：默认配置下 `steps.py` / `collector.py` / `eta.py` / `summarizer.py` 未 import `urllib` / `requests` / `httpx` / `openai` / `anthropic`；且 `Collector.collect()` 内**零**摘要调用（monkeypatch 计数断言）
7. **摘要兜底预算**（开启时）：正常任务 0 次 / stuck 任务 ≤ 1 次 per 10 分钟 / 全局 ≤ 6 次 per 小时 / 缓存命中不再调用 / 单次超时 8s 后降级

**必须保持通过的既有测试（回归护栏，一个都不能红）**
`test_ghost_filter.py`（幽灵任务过滤）、`test_waiting_shadow_fold.py`（影子折叠）、
`test_retry_stall_alert.py` + `test_stall_detection.py`（真卡顿）、`test_prober.py`（探活）、
`test_rounds_and_review.py`（轮次/验收）、`test_item_actions.py`（待拍板归属 Bot 与标题）、
`test_reopened_worker_visibility.py`、`test_ui_state.py` + `test_ui_polish.py`、
`test_portability.py`（便携打包）、`test_single_instance.py`、`test_progress_files.py`。

### 5.3 热更新验证步骤（阶段 2 执行，**本阶段不做**）

1. `C:\workspace\orca-progress-tray\.venv\Scripts\python.exe -m pytest -q` 全绿。
2. 确认当前托盘进程归属（**本机存在两个 `pythonw -m orca_progress_tray` 进程，PID 12136 与 12812**），
   用 `scripts\stop-tray.ps1` 停掉旧实例后再启动，避免"改了没生效"。
3. `scripts\start-tray.ps1` 启动 → 托盘图标出现 → 悬浮窗展开。
4. 人工验收清单：
   - [ ] 运行中任务**不再**出现 `预估 N%` / `95% 收尾中` / `预计还需 X 分钟`
   - [ ] 卡片第 6 行显示大白话步骤 + 步骤计时
   - [ ] 制造一次 `sleep 300` 的 worker → 150s 后变琥珀、300s 后显示 `卡在：正在执行命令：sleep 300（已 5 分）`
   - [ ] 该卡点**不**触发探活、`tray_state` 不变红
   - [ ] 「待拍板」仍显示归属 Bot + 标题 + `#number`
   - [ ] 幽灵任务仍被过滤
   - [ ] 摘要兜底**默认关闭**（菜单未勾选）；手动勾选后，仅对已卡住且本地看不懂的步骤触发，且 10 分钟内不重复
   - [ ] 摘要结果只改「在做什么/卡在哪一步」文案，**不出现**任何百分比或剩余时间
   - [ ] 任务管理器中托盘进程 CPU < 1%、内存增量 < 30 MB（空闲 10 分钟观察）
5. 便携打包：`scripts\build-release.ps1` + `scripts\verify_release.py` 通过（新增文件 `steps.py` / `summarizer.py` 需被 PyInstaller 收集）。

---

## 附录 A：实测证据索引

| 结论 | 证据 |
|---|---|
| Orca session → OpenCode session 映射 | `agent_session_records` 实测：`7442e1f5-...` → `adopted_native_id = ses_d56aba645ffe8hQRazuaevzTLQ` |
| journal tool-call 结构（四种 provider 一致） | 实测 `body` keys：`callId / input / kind / name / state`（+ `output` / `exitCode` / `durationMs`） |
| 工具名分布 | 最近 400 条 tool-call：`shell` 237 / `write` 59 / `read` 56 / `execute` 31 / `grep` 5 / `write_file` 4 / `edit` 3 / `edit_file` 3 / `read_file` 1 / `skill` 1 |
| Q1/Q2 索引有序（无临时排序） | EXPLAIN：`SEARCH journal_items USING INDEX journal_items_visible_position (session_id=? AND epoch=?)` |
| 现有查询有临时排序 | EXPLAIN：`SEARCH ... USING INDEX journal_items_ordinal (session_id=?)` + `USE TEMP B-TREE FOR ORDER BY` |
| 单会话数据量小 | 15 分钟会话：`journal_items` 63 行 / `journal_events` 336 行 |
| `worker_presence.fence` 不可用 | `turn:2:seq:956` vs `journal_items.sequence` 最大 373 / `journal_chat_state.last_sequence` 336 |
| `worker_presence.updated_at` 不可用 | 实测等于 `dispatched_at`，未持续刷新 |
| `attempt_observation_facts` 为空 | 本机结构化 worker 0 行 |
| opencode `session_part` 结构 | `type ∈ {tool, reasoning, text}`；tool `state.status ∈ {running, completed, streaming}` |
| opencode `session_message` 首 token 信号 | `data.time = {created, firstToken, streamed, completed}` |
| 索引命中（opencode） | `SEARCH session_message USING COVERING INDEX session_message_session_time_created_id_idx (session_id=?)`；`SEARCH session_part USING INDEX session_part_session_message_idx (session_id=? AND message_id=?)` |

## 附录 B：本阶段未做（红线遵守声明）

- 未修改任何业务源码 / 测试 / 脚本 / 配置；仅新增/更新本规划文档。
- 未停止或重启任何进程（含两个正在运行的托盘进程）。
- 未对任何 SQLite 库执行写操作；全部连接使用 `file:...?mode=ro` 只读 URI。
- 本阶段调研与文档撰写全程未调用任何 LLM / 网络接口（文档内容全部来自本机只读实测）。
  **注意**：这是**本阶段**的事实，不是阶段 2 的硬红线 —— 阶段 2 允许按 §4.5 使用「按需 + 强冷却 + 缓存」的轻量摘要兜底。
