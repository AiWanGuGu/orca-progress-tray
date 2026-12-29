# Orca 实时进度托盘（orca-progress-tray）v1.5.0

> 仓库地址：<https://github.com/AiWanGuGu/orca-progress-tray>

面向 Orca 多 Agent 工作流的 **0-Token 本地只读** Windows 托盘 + 极简悬浮进度窗：读取本机 Orca 数据库、`progress/*.json` 与可选任务黑板，以深色磨砂卡片实时展示正在执行 / 收尾 / 等待中的 Bot 与 Worker 任务，并给出**动态步速 ETA、确定性工具线性耗时 / AI 推理诚实区间、全流程阶段拆解、步骤清单与实时活体心跳**，不调用任何模型、不修改 Orca 数据。

## 效果预览

> 以下两张均为真实 Qt 离屏抓拍拼图（`FloatingPanel.grab()`，1168×532，合成演示数据且已脱敏，不含任何个人路径或私人项目信息）。

### 图 1：v1.5 全新多场景实景拼图

![Orca 实时进度托盘 v1.5 多场景悬浮窗预览](assets/preview/preview_v1_5_stages.jpg)

展示确定性工具线性步速 ETA（`3/8 · 余 ~1m45s`）、AI 推理诚实区间（`约 2~4m`）、体量档位 `S/M/L` 与子项进度徽章，以及 500ms 实时活体心跳。

### 图 2：全流程五态阶段链预览

![Orca 实时进度托盘全流程五态阶段链预览](assets/preview/preview_v1_4_stages.jpg)

展示 `策划 › 执行 › 自检 › 终审` 四节点高亮流程链与 `第 N 轮返工中` 琥珀徽章，一眼识别任务当前环节。

## 核心特性

- **0-Token 本地只读采集**：仅以 `mode=ro` + `PRAGMA query_only=ON` 打开 Orca SQLite；不写库、不联网调用模型；无文件变化时跳过重算，异常时诚实告警。
- **动态步速重算 ETA（v1.5）**：从 `progress/*.json`、任务黑板、步骤/命令输出中提取明确子项进度（如 `3/8`、`第 2/3 组`、`已完成 4/10 项`、`[5/12]`、`step 3/6`），按本轮实测单步均速 `elapsed / step_done` 推算剩余时间，每完成 1 步自动重校准；第 1 步刚完成时做轻量平滑防尖峰，`≥2` 步由实测均速主导。
- **体量档位系数（v1.5）**：声明 `S` / `M` / `L` 档位后按 `0.55 / 1.0 / 1.85` 调整分阶段基线，让开工伊始（0/N 或尚无实测步速）的预估更贴合任务体量。
- **确定性工具线性耗时 vs AI 推理诚实区间（v1.5）**：
  - 确定性工具类（`ffmpeg` / `ffprobe` / `render` / `渲染` / `导出` / `转码` / `pytest` / `unittest` / `vitest` / `jest` / `build` / `pyinstaller` / `编译` / `打包` / `抓取` / `下载` / `scrape` / `crawl` / `compress` / `zip` / `copy` / `sync` 等命令，或 `workload_type="tool"`）输出精准可读的线性剩余时长，如 `3/8 · 余 ~1m45s`、`自检余 ~45s`。
  - AI 推理类（策划 / 分析 / 编排 / 代码生成 / 审核 / 返工、`planning` / `reviewing` / `awaiting_model`，或 `workload_type="ai"`）只输出诚实时间区间，如 `策划约 1~3m`、`约 2~4m`、`自检约 1~2m`；有实测步速/清单时收窄为 `[0.75×, 1.35×]`，仅 EMA/体量先验时为 `[0.65×, 1.6×]`；超出预期诚实提示 `本阶段已超 +2m`，绝不编造假倒计时或假百分比。
- **实时活体心跳（v1.5）**：复用已有最近活动时间戳（`last_activity_at` / 步骤时间 / journal / OpenCode / progress 更新），**零新增 SQL、零新增磁盘轮询**；步骤行右侧以彩色呼吸点展示 `刚刚活跃`、`2s 前有输出`、`3s 前工具活跃`、`12s 前工具活跃`、`8s 前思考中`、`2m 前有输出`、`3m 前活跃`、`10m+ 无新输出`；状态点按 `<15s` 翠绿、`15~60s` 柔青、`60~180s` 琥珀、`>180s` 暖橙分级。
- **步骤清单与体量档位（v1.5）**：`progress/*.json` 可选 `steps` / `checklist`、`size_tier` / `tier`、`step_done` / `step_total` / `step_unit`、`workload_type`、`heartbeat_at`；任务关联本地工作区时轻量只读 `<workspace>\_logs\blackboard.md` 前 ≤16KB/≤120 行（按 `(path, mtime_ns, size)` 有界缓存），提取 `体量: S/M/L` 与 Markdown 勾选清单（≥2 项才计入）；卡片 hover Tooltip 展示已声明的步骤清单勾选状态。
- **全流程阶段拆解（v1.4）**：每个运行中/收尾中任务按确定规则归属到五个阶段：
  - `planning` 策划/分析：读文件、检索、调研、分析、方案、澄清；
  - `executing` 正在执行：写入/修改文件、构建、生成、处理、脚本等实质落地；
  - `verifying` 自检/收尾：`pytest` / 单测 / lint / 类型检查 / 冒烟 / 打包校验 / 归档交付；
  - `reviewing` 移交审核/终审：子 Worker 已交卷进入协调器汇总或验收核查；
  - `reworking` 第 N 轮返工中：第 2 轮及以上或明确处于返工流程，保留内部主线子阶段索引，界面以琥珀色胶囊高亮「第 N 轮返工中」。
- **分阶段 ETA（v1.4 / v1.5）**：按任务类别 × 阶段记录 EMA 画像（冷启动先验：策划 90s / 执行 240s / 自检 90s / 终审 60s / 返工 180s），结合步速、清单、体量档位与负载类型输出诚实文案，不伪造百分比。
- **四节点流程链**：`策划 › 执行 › 自检 › 终审`，已完成节点柔和标识、当前环节高亮胶囊、未到节点浅灰；返工态高亮当前返工子阶段。
- **防抖与有界计时**：进入执行后单次读文件不会抖回策划；阶段切换时更新计时并把刚结束阶段的真实时长回馈 EMA；内存状态有界淘汰不泄漏。
- **诚实进度**：保留真实已用时间、历史同类区间参考（≥8 个真实样本才展示 p25/p50/p75）、`progress/*.json` 实测百分比单调高水位保护；不显示时间插值百分比或 95% 封顶。
- **四重幽灵过滤**：已完工 Worker 过滤、等待父任务影子折叠、标题/消息与会话归属匹配、`worker_done` / CLI `done` 完工宽限判定，避免重复卡片与幽灵任务。
- **卡顿探活**：API 重试快速升级（≥60s 或 ≥2 次重试）、长时间静默告警，可选 0-Token 探活（自动冷却、最多 2 次、失败退避持久化）。
- **步骤级监测**：从 journal / OpenCode 限频兜底 / dispatch 备注提取当前工具与命令，区分 warn / stuck 仅作步骤级提示，不误触发全局卡顿。
- **Windows 无黑框常驻**：`pythonw.exe` / 打包 exe 运行零控制台弹窗；外部 CLI 通过 `CREATE_NO_WINDOW` 隐藏调用；支持计划任务开机自启、Named Mutex 单实例、托盘菜单与悬浮窗拖拽置顶。
- **绿色便携打包**：PyInstaller onedir 绿色包 + 自动生成启动/取消自启 `.bat` 与使用说明，保留 SSL/hashlib/unicodedata 以支持可选摘要 HTTPS；构建产物自动脱敏扫描。

## 声明协议示例（v1.5）

### 1) `progress/*.json` 可选字段

```json
{
  "id": "render-batch",
  "title": "批量渲染 8 组短视频素材",
  "bot": "视频剪辑",
  "status": "running",
  "stage": "FFmpeg 转码输出中",
  "updated_at": 1798540205,
  "heartbeat_at": 1798540205,
  "size_tier": "L",
  "workload_type": "tool",
  "step_done": 3,
  "step_total": 8,
  "step_unit": "组",
  "steps": [
    {"title": "整理素材与命名", "done": true},
    {"title": "套底与字幕", "done": true},
    {"title": "批量转码 8 组", "done": false},
    {"title": "成片核验", "done": false}
  ],
  "workspace": "C:\\workspace\\demo-app"
}
```

- `steps` / `checklist` 支持字符串数组或 `{"title": ..., "done": bool}` 列表；未显式给 `step_done` / `step_total` 时自动统计完成/总数（总项数 ≥2）。
- `size_tier` / `tier`：`S` / `M` / `L`；`workload_type`：`tool` / `ai`；`heartbeat_at` / `updated_at` 用于活体心跳参考时间。
- 所有字段均可省略；缺失时完整回退 v1.4 既有行为。

### 2) 任务黑板 `_logs/blackboard.md` 示例

```markdown
# 项目黑板

体量: M

## 执行清单
- [x] 梳理迁移清单
- [x] 更新模型字段
- [ ] 补充专项单测
- [ ] 全量回归验收
```

- 支持 `体量: S/M/L`、`体量档位：M`、`size_tier: L` 声明；Markdown 勾选清单 `- [x] ...` / `- [ ] ...` 自动统计（要求总项数 ≥2）。
- 仅当任务关联本地工作区目录且 `<workspace>\_logs\blackboard.md` 存在时只读前 ≤16KB / ≤120 行，不新增数据库查询。

## 环境要求

- Windows 10/11（x64），Python 3.12+
- 已安装 Orca（用于读取其本地状态目录；未安装时托盘显示未检测到 Orca）
- 运行依赖：`PySide6>=6.8,<7`
- 可选依赖：`Pillow>=11,<14`（预览拼图/测试）、`pytest`（测试）、`pyinstaller`（打包）

## 快速启动

```powershell
git clone https://github.com/AiWanGuGu/orca-progress-tray.git
cd orca-progress-tray
uv venv --python 3.12 .venv
uv pip install --python .venv\Scripts\python.exe -e ".[test]"

# 运行全量测试
.venv\Scripts\python.exe -m pytest -q

# 直接以无控制台方式启动（开发态）
.venv\Scripts\pythonw.exe -X utf8 -m orca_progress_tray

# 或安装计划任务后通过任务计划程序脱离终端启动
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install-startup-task.ps1
Start-ScheduledTask -TaskName 'Orca Progress Tray'
```

停止与卸载：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\stop-tray.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\uninstall-startup-task.ps1
```

按需创建桌面快捷方式（动态解析当前仓库路径，不会写入个人路径）：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\create-desktop-shortcut.ps1
```

查看日志与进程：

```powershell
Get-Content "$env:LOCALAPPDATA\orca-progress-tray\logs\tray.log" -Tail 30 -Encoding UTF8
Get-CimInstance Win32_Process | Where-Object CommandLine -like '*orca_progress_tray*' |
    Select-Object ProcessId, Name, CommandLine
```

## 开机自启与打包指南

- 开机自启：`scripts/install-startup-task.ps1` 注册计划任务 `Orca Progress Tray`（当前用户交互登录触发、绿色无窗口、失败自动重启）；`scripts/uninstall-startup-task.ps1` 移除。
- 绿色便携打包（无需目标机器安装 Python）：

```powershell
uv pip install --python .venv\Scripts\python.exe -e ".[build]"
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build-release.ps1
```

产物位于 `release\Orca实时进度托盘_v1.5_Win64绿色版.zip`，顶层包含主程序 exe、`_internal\`、开启/取消开机自启 `.bat` 与 `使用说明.txt`。打包脚本保留 SSL/哈希相关运行库，并调用 `scripts/verify_release.py` 对文件夹与最终 ZIP 做隐私与禁带文件巡检；如项目需要额外禁止词，可通过环境变量 `ORCA_RELEASE_FORBIDDEN_TOKENS`（每行一个）注入，不写入仓库。

## 悬浮窗实拍预览

- 上方 [`## 效果预览`](#效果预览) 已内嵌两张实景拼图：`assets/preview/preview_v1_5_stages.jpg` 为 v1.5 六场景真实 `FloatingPanel` 离屏 `grab()` 拼图（确定性工具线性步速、AI 推理诚实区间、步骤清单重校准、自检线性测试、移交终审、第 2 轮返工 + 长静默琥珀心跳），整图 1168×532（单格 368px）；`assets/preview/preview_v1_4_stages.jpg` 为 v1.4 五阶段历史对照拼图，同为 1168×532。
- 重新生成（全程 `QT_QPA_PLATFORM=offscreen`，不弹出任何桌面窗口）：

```powershell
.venv\Scripts\python.exe scripts\render_stage_preview.py
```

## 配置与环境变量

所有可写状态默认位于 `%LOCALAPPDATA%\orca-progress-tray\`（`settings.json`、`probe_state.json`、`duration_profile.json`、`logs\tray.log`、`tray.pid`）。应用不会修改 Orca 数据库。

| 变量 / 文件 | 说明 |
| --- | --- |
| `ORCA_PROGRESS_TRAY_STATE_DIR` | 覆盖本地状态目录（测试/隔离运行） |
| `ORCA_PROGRESS_TRAY_ROOT` | 覆盖源码模式下的应用根目录解析 |
| `ORCA_PROGRESS_TRAY_MUTEX` | 覆盖单实例 Named Mutex 名称 |
| `ORCA_CLI_PATH` | 指定 `orca` CLI 路径（用于兜底采集与探活） |
| `ORCA_PROGRESS_DIR` | 覆盖 `progress/*.json` 目录 |
| `ORCA_DURATION_PROFILE_PATH` | 覆盖 `duration_profile.json` 路径 |
| `ORCA_STEP_SUMMARY=1` | 允许可选步骤摘要兜底（默认关闭；还需在托盘菜单勾选） |
| `ORCA_RELEASE_FORBIDDEN_TOKENS` | 打包巡检附加禁止词（每行一个，不落库） |
| `%LOCALAPPDATA%\orca-progress-tray\settings.json` | 用户设置（如 `auto_probe`）；公共合并读写、原子写入，请勿手工清空 |

`duration_profile.json` 为 v3 格式，兼容旧版文件的安全升级：缺少分阶段字段时自动补充分阶段冷启动先验；损坏或旧版不完整文件会回退冷启动基线并保留类别画像结构。分阶段数据保存于顶层 `stages`（按类别 × 阶段 EMA + 样本计数），继续使用唯一临时文件原子写。

## 目录结构

```text
orca-progress-tray/
├─ src/orca_progress_tray/
│  ├─ collector.py          # Collector 门面、RLock 采集、装配、v1.5 步速/黑板/心跳接入
│  ├─ db_queries.py         # 只读 SQLite 连接、schema 缓存、合并投影查询
│  ├─ step_extractor.py     # journal / OpenCode 限频 / 会话步骤提取
│  ├─ shadow_fold.py        # 幽灵过滤、等待影子折叠、标题匹配、进度覆盖
│  ├─ steps.py              # 步骤解析、阶段推导、v1.5 步速/清单/档位/心跳 helpers
│  ├─ eta.py                # 诚实进度、v3 耗时画像、动态步速与工具线性 / AI 区间 ETA
│  ├─ models.py             # TaskItem / Snapshot 数据模型（含 v1.5 字段）
│  ├─ floating_window.py    # 悬浮窗与 FloatingPanel 自绘卡片（徽章/呼吸心跳）
│  ├─ tray_app.py           # 托盘控制器、轮询线程、菜单与唤醒
│  ├─ prober.py             # 0-Token 卡顿探活与状态持久化
│  ├─ summarizer.py         # 可选步骤摘要兜底（默认关闭）
│  ├─ state_io.py / paths.py / single_instance.py / autostart.py
│  ├─ icons.py / winproc.py / orca_launcher.py / __main__.py
├─ scripts/
│  ├─ build-release.ps1 / verify_release.py / pyinstaller_entry.py
│  ├─ install-startup-task.ps1 / uninstall-startup-task.ps1
│  ├─ start-tray.ps1 / stop-tray.ps1 / create-desktop-shortcut.ps1
│  ├─ preview_render.py / render_stage_preview.py
├─ tests/                   # pytest 单测（含 v1.5 步速/区间/清单/心跳/渲染/脱敏）
├─ assets/                  # 应用图标与脱敏后的演示预览图
├─ docs/                    # 设计文档
├─ pyproject.toml
├─ .gitignore
└─ README.md
```

## 测试命令

```powershell
# 全量单测
.venv\Scripts\python.exe -m pytest -q

# 仅 v1.5 新增专项
.venv\Scripts\python.exe -m pytest -q tests\test_v15_pace_heartbeat.py

# 生成 v1.5 六场景悬浮窗实拍拼图（默认 _logs/v1.5_preview.jpg）
.venv\Scripts\python.exe scripts\render_stage_preview.py
```

## 隐私与脱敏

- 仓库内不包含个人路径、真实姓名、客户/项目名称、Token/Webhook 或本机计算机名；示例与测试统一使用 `C:\Users\demo`、`C:\workspace\demo-app` 等通用占位路径。
- 运行时状态文件（`settings.json`、`probe_state.json`、`duration_profile.json`、日志、`*.lnk`）与 `_logs/` 均已列入 `.gitignore`，不会随仓库分发；发布包由 `verify_release.py` 再次扫描。
- 本工具只读本机 Orca 状态，不上传任何数据；可选摘要兜底默认关闭，开启后仅在本地卡点且满足限频条件时调用用户自行配置的模型接口。
