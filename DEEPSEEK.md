# DEEPSEEK.md — 接手说明

> 本文件是 **变更记录 / 遗留事项 / 环境坑** 的集合。
> 项目的事实性说明（架构、指令表、设计决策）在 [`CLAUDE.md`](CLAUDE.md)，两者不重复。

## 0. 背景

Project Kei 原本由 **Claude Code** 开发（`git log` 到 v2.1.1 为止的提交都是它做的）。
**2026-10-19 起由 DeepSeek 接手。** 本文件记录接手后发生了什么、哪些东西还没做、以及踩过的坑。

接手时的状态是失真的：`CLAUDE.md` 停在 v1.9.10 / 63 测试，而磁盘上已经是 v2.1.1 / 43 测试，
且有一个 793 行的 `plugins/agent` 完全没被记录。**不要相信旧文档的版本号和测试数。**

---

## 1. 提交历史（接手后）

| 提交 | 内容 |
|---|---|
| `9c062be` | **v2.1.2 基线**：托盘图标换成 `kei_bot_icon.ico`；`.gitignore` 收敛（`data/`、`.claude/` 整体忽略）；版本 2.1.1 → 2.1.2 |
| `0213303` | **v2.1.3 修复批次**：6 个问题，见下节 |
| `0211b32` | 修正 `get_reply_text` 关于 `event.reply` 来源的错误注释 + 补 debug 日志 |
| `42752b1` | `.gitignore` 忽略 `snowluma_v*/`（升级备份目录） |
| 本次 | `CLAUDE.md` 重写为真实状态；新增本文件 |

**`9c062be`（v2.1.2）是约定的回滚基线。**

---

## 2. v2.1.3 修了什么（都实测验证过）

### 2.1 定时任务被误删（**真 bug，影响已上线功能**）
`scheduler.reload_targets()` 原本按 job id 差集无差别删除：

```python
for job_id in current_jobs - wanted_ids:
    scheduler.remove_job(job_id)
```

`monitor` 和 `agent` 共用同一个全局 APScheduler，所以 **任何一次 `add` / `remove` 都会把
`agent` 的 `daily_*` 和 `scheduled_msg_*` 一起抹掉**。改为只删 `job.func is poll_source` 的任务。

> 实测：修复前 `reload_targets()` 后 `daily_123456` / `scheduled_msg_42` 消失；修复后在 add 与 remove
> 两条路径下都存活，同时轮询任务正常增删。

### 2.2 `DB_PATH` 导入时固化
`utils/db.py` 原本 `from config import DB_PATH` 后 `sqlite3.connect(str(DB_PATH))` —— 导入即定死。
后果不只是"改配置不生效"：**`tests/conftest.py` 的临时库 fixture 从来没真正生效过**，
43 个测试一直在读写**生产库** `data/db.sqlite3`。

改为 `db_file()` 每次现读 `DATA_DIR / config.db_path`，`get_conn()` 按路径缓存连接
（路径变了就关旧连接重开），并新增 `close_conn()`。

> 实测：修好后 6 个 test_dedup 从失败转绿，43 passed。`conftest` 里补了 `close_conn()`
> 以便清理临时库（Windows 不释放句柄就删不掉文件），现在单次测试运行新增残留 **0** 个。

### 2.3 B站直播每轮多打一次接口
`bilibili_live.fetch()` 每次只要在播就调 `_get_username()` 查主播名，而主播名是不变的。

> 实测（mock 计数）：修复前 3 次 fetch 共 **6 个**请求（`get_info` + `card` 成对），
> 修复后 **4 个**（首轮 2 个，之后每轮 1 个）。主播名缓存在 source 实例上，
> 而调度器对同一目标复用同一实例，所以稳态每轮 1 个请求。

### 2.4 `remove_target` 删除范围过宽
原本只按 `target_id` 删 `pushed_items` / `live_status`，会误删同 id 的其它平台记录
（如 B站直播间 123 与 B站动态 UID 123）。改为 `rpartition("_")` 拆出
`platform + item_type` 两列精确匹配。

### 2.5 记忆缓存不失效
`_mem_cache` 只在部分写路径失效。除了 `delete_memory_by_keyword`，
**`replace_memories`（自动整理后全量替换）和 `cleanup_memory` 也漏了** ——
意味着每次自动整理完记忆，去重判断仍在用旧缓存。三处都补上 `_invalidate_cache()`。

### 2.6 token 计价写死
`handle_llm_usage` 里 `price_prompt = 2.02 / price_completion = 3.02` 硬编码，
但 provider 可能是 DeepSeek 也可能是 Gemini，单价必然不同。
改为 `config.llm_price_prompt` / `config.llm_price_completion`，**默认值保持原数字不变**
（我没有猜真实单价，需要用户自己在 `.env` 覆盖）。

### 2.7 清理项
- 删除零调用的 `load_short_term_global` / `cleanup_short_term_global`（全局记忆方案废弃后的遗留）
- 删除零引用的 `Config.onebot_ws_hosts`（适配器直读 `ONEBOT_V11_WS_URLS`，此项纯误导）
- 删除 `config.DB_PATH`（2.2 的病根，留着怕被误用）
- `UNKNOWN_MSGS` 移到首次使用之前（原先靠运行时解析侥幸能过）
- `memory.py` 去掉未调用的 `load_short_term` 导入
- `_flush_buffer` 里恒为真的死分支简化（行为不变）
- 修正过时测试 `test_fetch_both_fail`（它假设斗鱼官方失败后回退镜像，但实现是故意不回退的）

---

## 3. 明确**不改**的东西（用户已确认是设计）

| 项 | 说明 |
|---|---|
| `llm_enabled_*` 每次启动清零 | `_llm_startup()` 主动清零。**每次重启都要重新 `@Kei KEI ON`**，否则 `@Kei` 会被 priority 99 的兜底接走回固定台词 |
| `add` / `hello` 无权限校验 | 任何群成员都能加监测目标、开关问候；只有 `remove` 校验群主/管理员 |
| `startswith` 大小写敏感 | `@Kei kei on` 不生效，必须 `KEI` |

---

## 4. 遗留事项

### 4.1 `voice.txt` 路径不一致（已确认是死代码，无需修复）
`llm_chat/__init__.py::_learn_from_voice()` 读的是 `data/voice.txt`，
但实际文件在 **`data/seen/voice.txt`**。

**但这只是表象。** 该函数真正的提前返回点在**更前面**的守卫：

```python
if any("[语音风格]" in m or "[性格特点]" in m for m in existing):
    _VOICE_LEARNED = True
    return          # ← 这里就先返回了，根本走不到读文件的代码
```

而数据库里**已经存在 5 条 `[性格特点]` 记忆**（另有 10 条 `[说话风格]`），
所以守卫必然命中 —— **就算把路径改对，函数也在到达之前就返回了，改路径不会有任何效果**。

结论：这条路径对人设没有实际缺失。当前长期记忆里已有 15 条 `importance=1.0` 的
风格/性格条目（`_learn_voice()` 从 20 多条预设台词提炼的那条路径是正常工作的）。
**除非想"重新学习"（需要先删掉这 15 条再从 `data/seen/voice.txt` 重跑），否则不用动。**

### 4.2 中文长期记忆检索几乎无效（暂不修）
`database.search_memory()` 用 `query.split()` 切词，中文整句会变成一个 token 再 `LIKE '%整句%'`，
基本匹配不到。**但 `memory.recall()` 全项目零调用**，`search_memory` 唯二用处是
`agent._seed_kei_claude_memory()` 查一次 Claude 关系记忆。所以影响面极小。
真要做检索时应该整体设计（目前 `build_context` 是固定灌 `get_all_memories(limit=40)`）。

### 4.3 调度器共享架构偏脆
`monitor` 和 `agent` 直接操作同一个全局 `scheduler` 实例（`agent` 用
`from plugins.monitor.scheduler import scheduler`）。2.1 的修复只堵住了"误删"这一个口子，
架构上仍然是隐式耦合。若以后再加定时类功能，建议给 scheduler 加一个带命名空间的注册封装。

### 4.4 `data/_*_diag` 调试残留
`data/` 下有 4 个 7 月的诊断文件（`_douyu_fetch_diag` 等），是历史排查留下的。
属于用户数据，**我没有删**，且 `data/` 已整体 gitignore。

### 4.5 测试覆盖盲区
43 个用例只覆盖 `monitor`（解析/去重/格式化/WBI）和斗鱼双 API。
**`llm_chat` 和 `agent` 完全没有测试** —— 这两个插件目前只能靠人工回归。
改动它们时至少跑一次 4 插件加载冒烟（见第 6 节）。

---

## 5. SnowLuma 升级记录（1.12.9 → 2.0.3）

2026-10-19 完成。**不是**从用户以为的 1.11.2 升的 —— 实际安装的是 1.12.9
（`package.json` 的 `version` 字段证明，`downloads/` 里没有 1.12.9 的包，应是 WebUI 内置更新器升上去的）。

### 5.1 关键事实
- **唯一硬门槛是 Node ≥ 24**（`check-node-version.cjs` 硬闸）。本机 v24.17.0 ✅
- `native/` 必须与应用**成套**替换：1.x 用 Node 内置 `node:sqlite`，
  2.0.3 换成 `@appthreat/sqlite3` 原生扩展（新增 `native/sqlite/`）。**绝不能只覆盖 `index.mjs`**
- 发行包是**纯运行时**，不含 `config/` `data/` `logs/`；`release.json` 列出精确的 9 个条目
- 数据迁移是 **copy-only + `ALTER TABLE ADD COLUMN`**：`media.db` 的媒体元数据被复制进
  `messages.db` 的 `legacy_media_*` 表，**源文件保留**
- 升级方式：**新目录安装 + 搬 config/data**，不要新旧混放

### 5.2 实测迁移结果
`legacy_media_entries` 4133 行、`legacy_media_keys` 11144 行；
`messages` 表新增 `media_data` / `classification_version` / `sequence_authoritative` / `private_direction` 四列；
`media_migration_state` / `message_store_migration_state` 各 1 行。全部符合预期。

### 5.3 调研报告的两处**错误**（不要照抄）
| 报告结论 | 实际 |
|---|---|
| "EULA/PRIVACY 字节完全相同，无需重新同意" | **错**。两版文件 SHA-256 不同，协议版本从 `af07dc84e7818708` 变成 `dcb31a7b03a0b64d`，WebUI **需要重新点一次同意**（只挡面板，不影响 OneBot） |
| "SnowLuma 在 `event.reply` 中直接提供完整回复消息" | **错**。`event.reply` 是 nonebot-adapter 自己调 `get_msg` 造的，详见 CLAUDE.md 对应小节 |

### 5.4 回滚
旧版本完整保留在 `snowluma_v1.12.9_backup/`（含原始 config、data 及其 WAL、logs）。

```powershell
# 1. 停 v2.0.3（杀父进程）
Get-CimInstance Win32_Process -Filter "Name='node.exe'" |
  Where-Object { $_.CommandLine -match 'index\.mjs' } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
# 2. 必须清掉残留的 launcher cmd 窗口（见 6.2），否则目录被锁
# 3. 换目录
Rename-Item .\snowluma .\snowluma_v2.0.3_broken
Rename-Item .\snowluma_v1.12.9_backup .\snowluma
```

> ⚠️ v2.0.3 已就地改写 `messages.db`（加列加表）。回滚到 1.x 大概率能跑（1.x 见到多余列不报错），
> 但**官方没有回滚支持声明**，且此后新产生的媒体元数据只写进 `messages.db`，1.x 不认。
> 所以要么尽早回滚，要么把这个备份当成只读快照。

---

## 6. 环境坑（只有实际跑过才知道）

### 6.1 DSH 沙箱只允许写工作区**根目录**
在这个项目里，沙箱（workspace-write）下 `pwsh` 只能写 `H:\Agent\Project\Project_Kei\` 本身，
**子目录 `bot/` `data/` `tests/` `.git/` 全部拒绝写入**。表现为：
- `git commit` 报 `Unable to create '.git/index.lock': Permission denied`
- `pytest` 报 `sqlite3.OperationalError: attempt to write a readonly database`
- `.pytest_cache` 报 `WinError 5 拒绝访问`

DSH 的 file 工具（`edit`/`write`/`read`）不受影响，只有 shell 受限。
遇到时不要怀疑代码 —— 先确认是不是沙箱。当前会话已放到 full access。

### 6.2 ⚠️ `launcher.bat` 的 `pause` 会留下孤儿窗口锁住目录
`snowluma/launcher.bat` 结尾是 `pause`，而 `start.bat` 用 **VBS 隐藏窗口**启动它。
后果：**node 被终止后，那个隐藏的 `cmd.exe /c cd /d ...\snowluma && launcher.bat` 会挂在 pause 上，
持有 `snowluma` 目录句柄，导致目录无法改名/删除。**

这个坑在升级时真的踩到了（rename 失败）。改 snowluma 目录之前必须：

```powershell
Get-CimInstance Win32_Process -Filter "Name='cmd.exe'" |
  Where-Object { $_.CommandLine -match 'snowluma' -and $_.CommandLine -match 'launcher\.bat' } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
```

同理，`start.bat` 的 `:wait_loop` 等 `data\.startup_ok` **没有超时**，
所以 SnowLuma 起不来时会静默卡在"等待 Kei 启动完成..."。
用户表示目前没出过问题，暂不修改。

### 6.3 版本号锁定 ⇒ `@status` 报旧版本是正常的
见 CLAUDE.md「版本号锁定」。**不要**把 `@status` 显示旧版本当成 bug，先看进程启动时间。

### 6.4 PowerShell 不支持 heredoc
`git commit -F - <<'EOF'` 会 `ParserError`。改用临时文件：

```powershell
$msg = @'
提交信息
'@
$tmp = Join-Path $env:TEMP 'msg.txt'
Set-Content -Path $tmp -Value $msg -Encoding utf8 -NoNewline
git -c i18n.commitEncoding=UTF-8 commit -F $tmp
```

### 6.5 别杀错的 node
本机同时跑着 Adobe Creative Cloud 的 `node.exe`
（`...\Adobe Creative Cloud Experience\libs\node.exe`）。
按 PID 操作前**务必先核对 `CommandLine` 里是否含 `index.mjs`**。

---

## 7. 工作约定

### 7.1 能实测就不要只读代码
接手后每次下结论都尽量拿证据：
- 改调度器 → 起真的 APScheduler，塞 `daily_*` / `scheduled_msg_*`，调 `reload_targets()` 看 job 集合
- 改 B站直播 → mock `AsyncClient` 数请求次数
- 改 `db.py` → 跑全量 pytest，对比修复前后
- 改插件 → 用真 `nonebot.init()` 加载 4 个插件做冒烟

### 7.2 4 插件加载冒烟（改任何插件后都该跑）
```powershell
# 在 bot/ 目录下，用真 nonebot.init() 逐个 load_plugin
# plugins.monitor / plugins.admin / plugins.llm_chat / plugins.agent
```
这是 `llm_chat` 和 `agent` 目前唯一的结构性保护（它们没有单测）。

### 7.3 说"未确认"而不是猜
版本号、字段名、API 行为这类，查不到就明确标"未确认"。
SnowLuma 那份调研报告就是反面教材：整体质量很高，但有两处把推断写成了结论。

### 7.4 凭据
`bot/.env` 里有**真实可用的** B站 Cookie（含 `SESSDATA` / `bili_jct`）、DeepSeek key、Gemini key。
该文件已被 `.gitignore` 覆盖且从未入 git —— 改动时不要让它进版本库，也不要把内容写进文档或日志。

---

## 8. 当前可信任的基线

```
版本        : Kei v2.1.4  /  SnowLuma 2.0.3-node (protocol v11)
测试        : 43 passed（.venv\Scripts\python -m pytest tests/ -q）
插件        : monitor / admin / llm_chat / agent  全部可加载
端口        : 5099 WebUI / 8080 OneBot WS / 3000 OneBot HTTP
Node        : v24.17.0（SnowLuma 2.x 要求 ≥ 24）
回滚基线    : 9c062be (v2.1.2)
SnowLuma 备份: snowluma_v1.12.9_backup/
```

### 推送路径验证状态（2026-10-19）
SnowLuma 2.0.3 上的三条推送路径**均已实测通过**：

- **`send_group_forward_msg`（B站动态合并转发）** ✅ 用户以真实 B站动态触发，
  转发正常展开、图片未丢。这是 2.0 改动最多的部分（v1.14.13/.14/.17/.21 连续在修），
  验证通过意味着升级最关键的兼容性风险已排除。
- **`send_group_msg`** ✅ 开机问候与 @ 回复均走此路径。
- **`send_tuwen_ark`（直播 Ark 卡片）** ✅ v2.1.4 起作为直播推送首选，
  失败自动回退普通图文消息。

代码上 `send_group_forward_msg` **全项目只有一处调用**：`monitor/formatter.py::send_dynamic_forward()`。
两个直播源（`bilibili_live` / `douyu_live`）的 `source_type` 都是 `live`，
在 `scheduler.poll_source()` 里经 `is_live` 分派到 `send_live_notification()`。
因此**只有 B站动态走合并转发**，即使只有 1 条动态也用转发。

---

## 9. Ark 卡片实测结论（踩过的坑，别再重试）

直播 Ark 卡片是逐条**真机验证**出来的，以下结论都是实测，不是推测。改动样式前先读这节。

### 9.1 唯一可用的发卡方式
只有 OneBot 动作 **`send_tuwen_ark`** 能正常渲染，7 个参数：
`user_id` / `group_id`（二选一）、`title`、`desc`、`summary`、`preview_url`、`jump_url`。

**❌ 不要试图自己拼 ark JSON 走 `json` 消息段。** 虽然 SnowLuma 的 `json` 段转换器可用
（`case "json"` + `toSegment`），但自拼的 `com.tencent.structmsg` 会被 QQ 判定为非法卡片，
客户端直接显示「**发送者版本过低，无法展示内容**」。`share` 消息段造的也是同一个模板，同样受限。

### 9.2 字段到底渲染在哪

| 参数 | 位置 |
|---|---|
| `title` | 卡片内第 1 行（粗体，直播标题） |
| `desc` | 卡片内正文，单段落，只能自然折行 |
| `preview_url` | 卡片右侧缩略图 |
| `jump_url` | 点击跳转（无可见文字） |
| `summary` | **气泡外面**的消息预览文字（不是卡片内标签） |

### 9.3 换行的坑
- 普通 `\n` 在 `desc` 里会被**直接删除**（连空格都不留，两段会粘连）
- `U+2028`（LINE SEPARATOR）**只有桌面 QQ 断行**，手机 QQ 会渲染成空格；
  两个连用 = 手机上约 3 个空格，且不会产生空行
- 结论：**desc 只用单行**，靠自然折行

### 9.4 改不了的东西
卡片底部固定有一行「**其他来源**」——QQ 给未注册来源的 ark 打的默认标签。
`send_tuwen_ark` 没有 `source`/`tag` 参数，自拼 JSON 又被拒收，所以**无解，接受它**。

### 9.5 卡片中间的大片空白
手机端正文下方到底栏之间会有一块空白，是该模板为容纳右侧缩略图预留的固定高度，
`send_tuwen_ark` 不暴露宽高参数，**改不了**。

---

## 10. 合并转发卡片实测结论（2026-10-19）

`send_group_forward_msg` / `send_private_forward_msg` 除 `messages` 外还接受 4 个
预览参数（SnowLuma 的 `forwardPreviewParams`）。**私聊逐条实测结果：**

| 参数 | 实测效果 |
|---|---|
| `source` | ✅ **就是卡片标题行**。传「哔哩哔哩」→ 标题显示「哔哩哔哩」 |
| `news` | ✅ **逐条接管中间预览行**，完全取代 QQ 自动拼的「昵称：正文首行」 |
| `summary` | ✅ 底部文字，控制「查看 N 条转发消息」 |
| `prompt` | ❌ **没有任何可见效果**。传了「B站动态」，标题仍显示默认的「xxx的聊天记录」 |

`news` 的元素形态：字符串，或 `{"text": "..."}` 对象。**条数应与节点数一一对应。**

不传任何参数时，标题是「群聊的聊天记录」（群）/「{节点名}的聊天记录」（私聊），
预览行由 QQ 用「节点 name：正文首行」自动拼 —— 这正是原来视频投稿会显示
**「昵称：昵称投稿了视频」** 双昵称的原因（节点 name 和正文首行都带了昵称）。

### 文案分工（v2.1.6 定稿）
**标题行说「谁做了什么」，预览行说「标题/正文」** —— 这样折叠状态下就能直接看到
视频标题 / 文章标题 / 动态正文。

| 类型 | 标题行 `source`（单条） | 预览行 `news` |
|---|---|---|
| 视频投稿 | `{昵称}投稿了视频` | `标题：{视频标题}` |
| 专栏文章 | `{昵称}投稿了专栏` | `标题：{文章标题}` |
| 图文动态 | `{昵称}发布了动态` | `{正文首行}` |
| 转发动态 | `{昵称}转发了动态` | `{转发评论首行}`（已剥掉正文自带的「昵称：」前缀） |

多条合并时标题行退化为 `B站动态 · N 条更新`，昵称下沉到各条预览行。

节点正文（展开后看到的）同步调整：**不再重复昵称**（节点发送者名已承担），
各类顺序为 —— 视频：标题 → 封面 → 简介 →（正文）→ 链接；专栏：标题 → 封面 → 链接；
图文/转发：正文 → 图片 → 链接。

`send_dynamic_forward()` 带参数发送失败时会自动重试不带参数，避免丢推送。

> 只在**私聊**验证过。群里是否完全一致尚未实测，所以保留了失败回退。

---

## 11. 人设架构重构（v2.1.8）

### 11.1 重构前的四个问题

爆发点是核对 `llm_memory` 时发现的：**49 条长期记忆里有 32 条是 imp=1.0 的锁定条目**，
而 `build_context()` 只取 `ORDER BY importance DESC LIMIT 40` ——
锁定条目占满 80% 名额，**17 条可整理记忆里有 9 条永远进不了上下文**。
被挤掉的恰恰是近期、具体的事实（老师的告白、某部动画、某次对话），
留在 prompt 里的全是泛化的人设条款。

连带查出另外三个问题：

1. **规则打架**：`persona.py` 写「禁止括号」，记忆 #37 写「可酌情少量使用括号描写心理和动作」
2. **三重冗余**：`persona.py` 的性格段 + 15 条 `[说话风格]`/`[性格特点]` 记忆描述同一批特质
3. **`voice.txt` 是死代码**：见 4.1，守卫先返回，路径修了也没用

### 11.2 决策与落地

| 项 | 决策 | 落地 |
|---|---|---|
| **A** | 统一括号规则：**允许少量括号内心理/动作描写**，禁止括注语气元信息 | `persona.py`「输出格式」重写 |
| **B** | 记忆预算分层，互不挤占 | `memory.py` 用 `MEMORY_LOCKED_LIMIT=20` + `MEMORY_FACT_LIMIT=30`，新增 `get_locked_memories()` / `get_fact_memories()` |
| **C** | 人设收敛到 `persona.py`，数据库不再存风格条目 | 见 11.3 迁移 |
| **D** | 保留自动学习能力但**默认关闭** | 新增 `config.persona_autolearn`（默认 `False`），门控 `_learn_voice()` / `_learn_from_voice()` |

**D 为什么是"关掉"而不是"重跑"**：C 已经把 15 条风格记忆的内容人工合并进 `persona.py`。
若按 D 原意重跑蒸馏，结果会**写回 `llm_memory`**，立刻与 `persona.py` 形成两个真源 ——
那正是这次要解决的问题。所以正确做法是把它降级为「需要重新蒸馏时才临时打开的工具」，
日常保持关闭。

### 11.3 数据库迁移

删除了 **23 条**已被 `persona.py` 接管的记忆：

- 身份重复：`1`（创造者/原型）、`2`（称呼规则）
- 规则类：`4`、`5`、`6`、`11`、`31`、`37`
- 说话风格/性格：`13`–`27`（共 15 条）

**49 → 26 条**（锁定 10 / 可整理 16）。

留档位置：
- 整库备份：`_backup/db_before_persona_refactor.sqlite3`
- 被删条目原文：`_backup/persona_migrated_memories.txt`

### 11.4 效果

| | 重构前 | 重构后 |
|---|---|---|
| PERSONA_PROMPT | 1810 字符 | 2951 字符 |
| 长期记忆注入 | 40 条（含 32 条锁定，9 条事实永远进不来） | 26 条（全部装入，无遗漏） |
| 记忆块字符数 | ~2000 | 1313 |
| 系统提示总量 | ~4000 | 4480（基本持平） |

信息量没减少，但**去掉了重复、消除了矛盾、近期事实不再被挤掉**。

### 11.5 后续可以做的

1. **事实类记忆还有重复**：迁移后仍有明显重叠，例如
   `#8`（名字来源于 Key）与 `#12`、`#6`/`#7`/`#10`/`#20`（同一次「活下去/守护老师」的誓言）、
   `#1` 与 `#11`（爱丽丝往事）。自动整理只在记忆数 > 50 时触发，现在是 26 条，**永远不会触发**。
   要清理得手工合并，或调低 `TIDY_THRESHOLD`。
2. `_learn_voice()` / `_learn_from_voice()` 现在是死代码（默认不调用），
   保留是为了将来重新蒸馏人设；如果确定不要，可以整段删除。
3. 重做 LLM/agent 时，`persona.py` 这种「人设即代码」的形态应该保留 ——
   它能 diff、能 review、能跟着版本回滚，比散在数据库里强得多。

---

## 12. 回复分段 + 图片识别（v2.1.9）

### 12.1 三个问题

用户反馈「连问几句她只答一次，有时干脆无视」，查下来是三个独立原因：

1. **图片消息被静默丢弃**（最严重）
   ```python
   if has_media(event):
       return      # 带图片/视频的消息直接 return，连记忆都不进
   ```
   `@Kei` 和自由聊天两条路径都有这一句。用户发图 = 什么都不会发生。

2. **冷却丢弃回复**
   `_flush_buffer` 里冷却未到时 `return`，消息虽写进短期记忆但**永远不回复**。

3. **没有任何多段回复机制**
   `@Kei` 路径用 `finish()` 一次发完，回复再长也是一条。

### 12.2 修复

| 问题 | 修复 |
|---|---|
| 图片丢弃 | 删掉 `has_media` 门禁，改为 `extract_images()` 取图；只在「既无文字又无图」时跳过 |
| 冷却丢弃 | `memory.cooldown_remaining()` 返回剩余秒数，调用方 `await asyncio.sleep()` **等它过去再答**，不再丢弃 |
| 单条回复 | `_split_reply()` 按 `[SEP]` 拆分，`MAX_REPLY_SEGMENTS=3` 限段，段间 `REPLY_SEGMENT_DELAY=0.6s` 依次发 |

### 12.3 图片识别的实测结论（重要）

用一张「红底白字 KEI 42」的图逐项验证：

| 结论 | 证据 |
|---|---|
| `deepseek-v4-flash` **支持视觉** | 正确读出「KEI 42」和红色背景 |
| **可直接传外部 URL**，不需要下载+base64 | 传 B站封面 URL，模型准确描述「粉色长发戴发饰的少女端着狙击步枪」 |
| ⚠️ **必须关掉 thinking** | 开着时 200 个 `max_tokens` 全被 `reasoning_tokens` 吃光，`content` 返回空串、`finish_reason=length` |

`client.py` 默认就发 `thinking: {"type": "disabled"}`，所以**不要改这个默认值** ——
一改图片识别就会静默失效（返回空回复）。

### 12.4 实现要点

- `MAX_IMAGES_PER_MESSAGE = 3`（图片每张约 250+ prompt token）
- `build_context(images=...)`：**只把当前消息**发成多模态
  `[{"type":"text",...}, {"type":"image_url",...}]`；历史消息的图片不重发
  —— QQ 图片 URL 有有效期，重复计费也没意义
- 自由聊天的缓冲区条目加了 `images` 字段，一批消息里最多合并 3 张图
- `persona.py` 补两条：可用 `[SEP]` 拆多条（但默认只发一条）；能看到图片内容

### 12.5 端到端验证

```
deepseek-v4-flash  prompt=3045 completion=27
content: '粉色长发戴蓝发饰的少女正侧身端着狙击枪瞄准呢……等等，这画风怎么这么眼熟。'
```

4096 的上下文里含 1 张图，模型正确识图且回复已经是 Kei 的语气。

### 12.6 还没做的

- **多图理解**：一次塞 3 张图模型容易只看第一张，没有做特殊处理
- **视频**：完全没处理（`extract_text` 里也没有 video 分支，纯视频消息会被跳过）
- **图片过期**：QQ 图片 URL 有时效，如果排队很久（比如冷却等待）可能失效 —— 目前没做重取

---

## 13. Pixiv 画师作品推送（v2.2.0）

### 13.1 需求

`add pixiv <画师UID>` 订阅画师，新作品推送到群；**Pixiv 标记为 R18 的跳过**，其余推送。

### 13.2 上线前的实测（每条都真机验证过）

| 问题 | 结论 |
|---|---|
| 免登录能用吗 | ✅ 能。`ajax/user/{uid}/profile/top` 直接返回作品列表 |
| R18 标记在哪 | ✅ 每条自带 `xRestrict`（0=全年龄 1=R18 2=R18G），**不用额外查详情** |
| 能用 `sl` 判 R18 吗 | ❌ **不能**。全年龄作品上 `sl` 见过 2 也见过 6，那是别的分级维度 |
| 图片能直接传 URL 吗 | ❌ **不行**。`i.pximg.net` 无 Referer 返回 **403**，QQ 拉图不带 Referer ⇒ 必裂 |
| 国内能直连吗 | ❌ **不能**。真直连全部 ConnectTimeout，必须走代理 |
| `tags` 结构 | ⚠️ `profile/top` 是**字符串列表**，`illust/{id}` 是 `[{"tag":...}]` 对象列表，两种都要兼容 |
| base64 发图支持吗 | ✅ SnowLuma 的 `inlineBase64Payload()` 认 `base64://`，实测 2MB 请求体也能发 |

**关于"直连"的一次误判**：最初我用 `httpx.AsyncClient(proxy=None)` 测出"直连可用"，
但 `trust_env` 默认 `True` → httpx 调 `urllib.getproxies()` → **Windows 上它读注册表的系统代理**，
所以那次其实一直在偷偷走 Clash。加 `trust_env=False` 后才暴露真实情况。

### 13.3 关键设计

| 项 | 决定 |
|---|---|
| 平台 key | `pixiv_illust`（带下划线，因为 `remove_target()` 用 `rpartition("_")` 拆平台名） |
| 用户输入 | `pixiv` / `px` 由 `PLATFORM_ALIASES` 映射到 `pixiv_illust` |
| 轮询 | `profile/top` 一次请求，`pixiv_poll_interval` 默认 **300 秒**（B站是 30 秒，分开） |
| R18 过滤 | `xRestrict != 0` 跳过；`isMasked` 跳过；**不过滤 AI**（用户明确要求只看 R18） |
| 图片数量 | 最多 `pixiv_max_images = 9` 张；超过 9 页时末尾加一行 `（全部图片请查看链接）` |
| 图片处理 | 下载（带 Referer）→ 等比缩到长边 ≤1200 → JPEG q85 → base64，**全程内存不落盘** |
| 首次订阅 | 静默同步：全部标记已推送，一条不发 |
| 重启补推 | 用数据库判断（不是启动时间戳），最多补 3 条，多出来的静默标记 |
| 补推形态 | 全部塞进**同一个合并转发**，不会刷屏 |
| 代理 | 不显式配，依赖 httpx 读系统代理 |

### 13.4 卡片格式

折叠状态可见两行：

```
{画师名}投稿了P站        ← source
{作品标题}                ← news
查看 1 条转发消息          ← summary
```

点开后：

```
{标题}
[图片 1]
...
[图片 N]                ← 最多 9 张
（全部图片请查看链接）      ← 仅当页数 > 9
                        ← 空行
链接：https://www.pixiv.net/artworks/{pid}
```

空行规则沿用之前摸出来的：紧跟**图片**的文本用 `\n`，紧跟**文字**的用 `\n\n`。

### 13.5 实现文件

| 文件 | 内容 |
|---|---|
| `sources/pixiv_illust.py` | **新建**。`PixivIllust` 数据源 + `fetch_page_urls()` + `_parse_tags()` |
| `media.py` | **新建**。`download_as_base64()` / `compress_to_jpeg()` |
| `formatter.py` | 新增 `build_pixiv_preview()` / `build_pixiv_forward_msg()` / `send_pixiv_forward()` |
| `scheduler.py` | 注册工厂、`poll_interval_for()`、`_sync_pixiv_new_items()`、推送分派 |
| `admin/commands.py` | `PLATFORM_ALIASES` / `PLATFORM_SHORT_NAMES`、add 校验、help |
| `cli.py` | 平台别名 + **修了一个既有 bug**（见 13.7） |
| `config.py` | `pixiv_poll_interval` / `pixiv_max_images` / `pixiv_max_image_side` |
| `tests/test_pixiv_illust.py` | **新建**，34 个用例 |

### 13.6 上线前用手动脚本验过的样本

| pid | 页数 | 结果 |
|---|---|---|
| 139242565 | 6 | 6 图全推，无提示行，1.5 MB → 请求体 2.01 MB，9.5 秒 |
| 149405647 | 1 | 单图分支，无提示行，462 KB → 101 KB |
| 147543315 | 6 | 6 图，4585 KB → 939 KB，请求体 1.22 MB，9.5 秒 |
| 148404748 | 2 | 卡片样式确认 |

实测压缩率稳定在 **75%～80%**，画质在 QQ 里看没有明显损失。

### 13.7 顺手修的既有 bug

`bot/cli.py` 一直是**跑不起来**的：它 `from plugins.monitor.database import ...`，
而 `plugins/monitor/__init__.py` 顶层就调 `get_driver()`，没有 `nonebot.init()` 直接 RuntimeError。
文档里写着的 `python cli.py add/list/remove` 从来没成功过。已加 `nonebot.init()` 修掉。

### 13.8 还没做的

- **多图理解**：9 张图一次发，客户端加载压力大，但没做分批
- **ugoira 动图**（`illustType=2`）：只能拿到静态帧，没特殊处理
- **登录态**：匿名够用；若出现漏推（画师更了但没推），再填 `PHPSESSID`
- **反爬兜底**：现在只靠 UA + Referer + 300 秒间隔，没做 403 退避和重试
- **标签**：已解析进 `item.extra["tags"]`，但没显示在卡片里

### 13.9 真机验证（2026-10-21 凌晨）

订阅了两个画师（`38297201` にんげんまめ、`99219552` ミリペパー），群 `1031343674`。

**首次静默同步**：01:39:06 完成，写入 33 条（uid 38297201）、01:39:53 写入 25 条（uid 99219552），
**全程没发任何消息**。

**强制触发一次真实推送**：为保证 `has_pushed_items()` 仍为 True（否则会被当成首次订阅再次静默），
只删每个目标**一条**记录，保留其余：

```
pixiv_illust/1031343674/38297201/139242565    （6 页）
pixiv_illust/1031343674/99219552/150503704    （ツムギ）
```

结果：

```
01:44:10  记录回写 139242565
01:44:34  send_group_forward_msg  source="にんげんまめ￤1日目東ア-31投稿了P站"
01:44:49  记录回写 150503704
01:44:56  send_group_forward_msg  source="ミリペパー投稿了P站"
```

计数回到 33 / 25，卡片参数（source / news / summary）全部带全。
**这是第一次真实走完「检测到新作 → 下载图 → 压缩 → base64 → 合并转发」的完整闭环。**

### 13.10 新目标立即首轮（v2.2.1）

上面验证暴露出一个体验问题：`add` 之后要**等满一个轮询周期**才第一次抓取。
B站 30 秒不明显，Pixiv 要等 5 分钟，很容易让人以为没生效（实测 01:34 加、01:39 才抓）。

修复：`reload_targets()` 给**新增**任务设 `next_run_time = now + 10s`
（`NEW_TARGET_FIRST_POLL_DELAY = 10`）。`start()` 不加这个 —— 启动时保持按各自间隔散开，
避免开机瞬间十几个目标同时轰出去被限流。

---

## 14. 大规模订阅：列表分页 + 限流（v2.3.0）

### 14.1 为什么现在才做

用户计划把 Pixiv 订阅扩到**数十乃至上百**。原来 `list` 一次输出全部目标，
100 个是一条超长消息，而且 `remove <序号>` 依赖这个列表 —— 翻 100 条去找编号，体验是崩的。

先做了一次数据审计，纠正了两个误判：

| 我一开始以为 | 实际 |
|---|---|
| 「36 个目标里 31 个非 Pixiv」 | 36 是**含软删除**的总行数，`enabled=1` 只有 **15** 个（非 Pixiv 12 + Pixiv 3） |
| 「21 条 `enabled=0` 是历史垃圾」 | **是软删除，有意为之**。`remove_target()` 设 `enabled=0`，`add_target` 的 `ON CONFLICT ... DO UPDATE SET enabled=1` 复用它 |

所以那 21 行**没动**。`CLAUDE.md` 里补了一条说明，免得以后又有人当垃圾清掉。

### 14.2 列表：命令拆开 + 分页

```
list                    → 只显示 B站 + 斗鱼
pixivlist [页码]         → Pixiv 订阅，每页 50，默认第 1 页
remove <序号>            → 序号来自 list（不含 Pixiv）
remove pixiv <UID>       → 按 UID 删除（也可用名字模糊匹配）
```

**排序选添加顺序（`id` 升序）而不是 uid**，理由：

1. **分页稳定** —— 新增订阅追加到末尾，前 N-1 页永远不变。
   按 uid 排的话，新订阅插到中间，后面每一页边界全漂移。
2. `add` 的回复里已经带了名字和 uid，用户不需要靠列表确认新订阅，"最新在前"的优势用不上。
3. 和现有 `list` 一致。

**序号只用于阅读**，删除一律用 UID —— 这样编号漂移不会导致删错。

**用户明确不要 `pixivfind` 搜索**，所以最终只有 `pixivlist [页码]` 一条命令。
页码参数只接受纯数字，不做关键词匹配，避免"数字既可能是页码又可能是 uid"的歧义。

**一个必须同步改的地方**：`list` 和 `remove <序号>` 都必须排除 `pixiv_illust`，
否则序号错位会删错目标。两处代码里都写了注释提醒。

### 14.3 限流：四道防线

100 个订阅 × 每 300 秒轮询 = 约 0.33 次/秒持续请求，而且**重启瞬间**所有任务原本会在
同一时刻（开机 + interval）一起触发 —— 100 个请求挤在几秒内，几乎肯定被 403/429。

| 防线 | 实现 |
|---|---|
| 间隔自适应 | `pixiv_interval_for(n) = max(pixiv_poll_interval, n × 6)`。20 个以内 300s，**100 个自动 600s**，总速率恒定 |
| 启动错峰 | `start()` 首轮 `next_run_time` 在 `[10s, interval]` 内随机 |
| 抖动放大 | `jitter_for()`：Pixiv 60s，其他平台 5s |
| 失败退避 | 403/429 → 300s 起指数退避（封顶 3600s）；网络错误 → 60s 起。日志明确写「限流」+ 退避时长 |

**退避是这次最实质的修复**。之前 `fetch()` 遇到非 200 只打一条 warning 就 `return []`，
调度器看到空列表就当"没更新"，于是**被限流和没新作在日志上完全一样**，
排查时会一直往错误方向找。现在有 `_fail_streak` / `_backoff_until` 状态，
`is_backing_off` 可直接查询，恢复时也会打一条「恢复正常（此前连续失败 N 次）」。

### 14.4 改动文件

| 文件 | 内容 |
|---|---|
| `admin/commands.py` | `list` 过滤、`pixivlist` 新指令、`paginate_pixiv()` 纯函数、`remove pixiv` 分支 |
| `scheduler.py` | `pixiv_interval_for()` / `jitter_for()` / 启动错峰 |
| `sources/pixiv_illust.py` | 退避状态机 `_register_failure()` / `_reset_backoff()` |
| `tests/test_pixiv_illust.py` | 新增分页、间隔自适应、退避共 15 个用例 |

### 14.5 还没做的

- `pixivlist` 只有分页，没有排序选项（比如按更新频率排）
- 100 个订阅时每轮 100 个请求，即使有自适应间隔，**仍在同一批响应里集中下载图片** ——
  如果同时有多个画师更新，图片下载会串行排队，推送可能延迟几十秒
- 没有"批量导入订阅"的命令，100 个只能一个个 `add`

---

## 15. 一次 21.5 小时的掉线排查（v2.3.1）

### 15.1 现象

2026-10-23 白天 Kei 完全失联，直到 22:26 才被手动重启。

### 15.2 定位过程（按证据强度排序）

**① 先找日志空档** —— 比逐行读日志有效得多：

```python
# 解析每行开头的时间戳，算相邻间隔
gaps = [(t2-t1) for t1, t2 in zip(rows, rows[1:]) if (t2-t1) >= 120s]
```

结果：`00:53:16 → 22:26:27`，**1293 分钟（21 小时 33 分）**。

**② 逐项排除**

| 猜测 | 结论 | 依据 |
|---|---|---|
| 系统关机/重启 | ❌ | `System` 日志 6013：系统自 10-22 12:48 起连续运行 83492 秒 |
| 休眠 | ❌ | 无 Kernel-Power 41/42/107 |
| 程序崩溃 | ❌ | `Application` 日志无 node.exe / python.exe 的 1000/1001 事件 |
| 被腾讯踢下线 | ❌ | 全文搜 `kick/下线/relogin/session invalid` 零命中；日志末尾是普通 `OK` 消息 |

**③ 关键推论**：如果只是被踢下线，node 进程应该还活着并尝试重连。
但进程整个消失 + 21.5 小时零推送（11 个 B站/斗鱼目标每 30 秒轮询，不可能毫无产出）
⇒ **整个服务被终止，不是连接问题**。

**④ 找唯一可能的终止路径**

全项目搜 `taskkill|os.kill|TerminateProcess`，只有 `tray.py` 两处：

```python
def _on_shutdown(self, icon, item):
    _kill_snowluma()                                      # 按端口 5099/5100/5101/8080 查杀
    (config.DATA_DIR / ".pid").unlink(missing_ok=True)
    os._exit(0)                                           # ← atexit 都不走，零日志
```

**⑤ 日志还原时间线**

```
00:51:1x   老实例被杀（同一秒有 4 次 Windows RestartManager 会话事件）
00:51:37   新实例启动（start.bat）
00:51:39   启动问候发到两个群
00:52:46   用户拍一拍，Kei 回拍并回复
00:52:52   用户发 @Kei pixivlist → Kei 回复「Pixiv 订阅 1–20 / 共 77」
00:53:07   用户："我2000多个关注"
00:53:16   用户："就筛出来70个订阅"
           ↓ 进程消失，零日志
22:26:27   SnowLuma starting（手动重启）
```

**结论**：`00:52` 时服务完全健康（v2.3.0 的 `pixivlist` 正常返回 77 个订阅），
用户说完话不到 1 分钟服务就没了 —— 与「误点托盘『关闭机器人』」完全吻合。

### 15.3 根因不是崩溃，而是「没有留下任何证据」

`os._exit(0)` 会跳过 atexit、跳过日志缓冲区刷新。加上 Windows 默认不开进程退出审计（4689），
事后无从判断是崩溃、被杀、还是点了菜单。**这才是真正需要修的东西。**

### 15.4 修复

`tray.py` 新增 `_log_shutdown()`，在**启动**和**托盘关闭**两处各写一行到
`data/logs/shutdown.log`：

```
2026-10-23 22:26:27  进程启动（托盘已就绪）        self_pid=32156  killed=[]
2026-10-24 01:20:03  托盘菜单「关闭机器人」        self_pid=32156  killed=[20780, 7972]
```

`_kill_snowluma()` 改为返回被终止的 PID 列表，记进 `killed`。

**排查口诀**（已写进 CLAUDE.md）：

| 日志表现 | 含义 |
|---|---|
| 有启动行 + 有退出行 | 正常从托盘关闭 |
| 有启动行 + **无**退出行 | 被外部强杀（taskkill / 任务管理器 / 会话注销） |
| 两行都没有 | 进程没起来，或不是这个入口启动的 |

### 15.5 顺带发现的隐患（未处理）

- **QQ.exe 当天崩了两次**（09:31、13:29，`ntdll.dll`/`QQNT.dll` 访问冲突 `0xc0000005`）。
  SnowLuma 靠 hook QQ 客户端工作，**QQ 崩溃会导致 Kei 失联**，而目前没有自动恢复机制。
- 托盘菜单只有一个「关闭机器人」，文案容易被理解成"关掉托盘/关掉推送"，**误点成本过高**。
  后续可考虑加二级确认（`关闭机器人 ▸ 确认关闭`）。

---

## 16. 记忆去重 + 图片并发下载（v2.3.2）

### 16.1 为什么突然又去重

v2.1.8 清理过一次（49 → 26 条），但**自动提取一直在加新记忆**，
到 v2.3.1 时又涨回 **35 条**，而且新的重复更离谱 —— 「骑在爱丽丝头上」这件事被记了 **3 遍**。

根因不是提取逻辑坏了，而是：

1. `remember.py` 确实会在写入前查 `get_mem_cache()`，但它查的是**整条完全相同**；
   同一事件换个说法（"Kei 很喜欢老师" vs "Kei 有点傲娇但喜欢老师"）就查不出来。
2. `TIDY_THRESHOLD = 50` —— 只有记忆数 **> 50** 才触发自动整理。
   35 条永远够不到，等于自动整理形同虚设。

### 16.2 本次处理（一次性手术）

35 → **27 条**：删 8、合并改写 4。

| 重复簇 | 处理 |
|---|---|
| `#8` 名字来源 Key + `#12` "打开未来的钥匙" | 合并成一条（锁定 1.0） |
| `#10` "天童ケイ承诺…" | 删除 —— `#6`（重启台词）与 `#7`（深夜誓言）已完整覆盖 |
| `#19` "Penny时墨承诺 level up" | 删除 —— `#7` 已含 |
| `#20` "你的诞生对我意义重大" | 删除 —— `#7` 已含 |
| `#1` 爱丽丝往事 + `#11`（更详细版） | 合并成一条 |
| `#25` 括号心情 + `#26` 恼羞成怒称系统bug | 合并成一条 |
| `#51` + `#52` + `#57` 骑爱丽丝头的图（三条互相矛盾） | 合并成一条中性的 |

**安全措施**：脚本对每一行都做了「内容必须包含预期关键字」的断言，不匹配就整体中止不提交。
第一次跑就是因为关键字写错（`#26` 里没有"括号"二字）直接中止，**库没被改动** —— 这个守卫值得保留。

留档：
- 整库：`_backup/db_before_memory_dedup_<时间戳>.sqlite3`
- 被删原文：`_backup/memory_dedup_removed_<时间戳>.txt`

### 16.3 图片并发下载：从 1.3x 到 3.1x

第一版只把 `for` 循环改成 `asyncio.gather` + 信号量，实测 6 张图 **只快 1.3 倍**（12.5s → 10.0s）。

两个真正的瓶颈：

| 瓶颈 | 现象 | 修法 |
|---|---|---|
| **每张图 new 一个 `AsyncClient`** | 每张都要重做 TLS 握手 + 建连，白花几百毫秒 | 整个批量共用一个 client |
| **Pillow 压缩在事件循环里** | `thumbnail` + JPEG 编码是同步 CPU 活，卡住整个 loop，并发等于没用 | `await asyncio.to_thread(compress_to_jpeg, ...)` |

改完以后 **10.2s → 3.3s（3.1x）**。

新增 `media.download_many_as_base64(urls, headers, *, max_side, quality, concurrency=4)`：
- 返回**与入参等长且同序**的列表，失败项是 `None`
- **不能过滤掉 None**，否则后续图片会整体错位（这条已在 docstring 里写明）
- `download_as_base64()` 保留为单张包装，内部转调批量函数

### 16.4 待办没有变化

上一轮列出的其余项（视频消息、llm_chat/agent 补测试、ugoira、标签进卡片、
pixivlist 排序、图片过期重取）**都按用户决定暂不处理**，见第 4 / 11.5 / 12.6 / 13.8 / 14.5 / 15.5 节。

---

## 17. 前缀缓存优化（v2.4.0）

### 17.1 动机

用户提了一个尖锐的问题：**「这套东西和我在网页版手动带一堆前缀发对话有什么本质区别？」**

答案是：**没有本质区别，而且网页版内部也是这么干的** —— chat completions 是无状态 API，
"AI 记得你"从来是客户端在重发。这是范式，不是实现缺陷。

但范式内仍有优化空间，而且方向很明确：**让重发的东西进缓存**。

### 17.2 原来的顺序为什么是错的

DeepSeek 按**前缀**自动做上下文缓存（响应里有 `prompt_cache_hit_tokens` / `prompt_cache_miss_tokens`）。
原顺序：

```
[0] persona      固定
[1] 群号 + 时间   每轮都变   ← 前缀在这里断开
[2] 长期记忆      固定 ← 本该可缓存，但因为位置靠后，永远 miss
[3+] 对话
```

也就是说：**1500 字符的长期记忆块每轮都在被重新计算**，纯浪费。

### 17.3 改动

| 文件 | 改动 |
|---|---|
| `memory.py` | `build_context()` 把 system 消息重排为 persona → 长期记忆 → 群号+时间 → 对话；并在 docstring 写明「固定内容必须在前」的约定 |
| `database.py` | `llm_token_usage` 新增 `cache_hit_tokens` / `cache_miss_tokens`；`_ensure_token_usage_cache_columns()` 用 `PRAGMA table_info` 做幂等 `ALTER TABLE` 迁移旧库 |
| `client.py` | 解析并记录两个缓存字段，日志行增加 `cache=hit/miss` |
| `__init__.py` | `@Kei LLM` 增加一行 `缓存命中 X / Y（Z%）`；分母用「命中+未命中」，避免迁移前的 0/0 稀释命中率 |

### 17.4 实测结果

同一上下文连发两次：

| | prompt | cache_hit | cache_miss | 命中率 |
|---|---|---|---|---|
| 第 1 次 | 2873 | 1664 | 1209 | 58% |
| 第 2 次 | 2873 | 2688 | 185 | **94%** |

**第一次 58% 恰好对应"只有 persona 被缓存"** —— 因为历史流量已经把 persona 前缀缓存住了，
但旧顺序让记忆块永远进不去。重排后第二次冲到 94%，证明长期记忆块也进了缓存前缀。

### 17.5 顺带确认的一件事

`prompt_cache_hit_tokens` 在**第一次**调用就有 1664，说明线上的真实对话早就在积累 persona 缓存。
也就是说这项优化**不需要等缓存预热**，重启后立刻受益。

### 17.6 还没做的

- **成本公式仍是全价**：`@Kei LLM` 用 `config.llm_price_prompt` 乘全部 prompt token，
  命中部分实际便宜得多，所以现在**显示的成本是高估的**。
  要算准需要再加一个 `llm_price_cache_hit` 配置项（按 DeepSeek 官网的缓存命中单价填）。
- 缓存只覆盖固定前缀，**对话部分永远是 miss**。想进一步降本只能走 B（按需检索记忆）。

---

## 18. 自然分段说话（v2.5.0）

### 18.1 需求

用户希望 Kei **像普通人打字聊天**：一次回复拆成 2~3 条发出来，
而不是一口气丢一整段。但明确要求：

- **不强制**，让 Kei 自己判断分不分
- `@Kei` 和自由聊天**两条通道都启用**
- **封顶 3 条**，避免拆得太碎

### 18.2 改之前的状态

基础设施其实早在 v2.1.9 就有了：`_split_reply()` 按 `[SEP]` 拆、`MAX_REPLY_SEGMENTS = 3`、
固定 0.6 秒间隔。但基本不生效，原因是**提示词在压制**：

> 如果确实想把回复拆成两三条发出去……**绝大多数时候只用一条**，不要为了显得活泼而刻意拆

模型很听话，于是从不拆。

### 18.3 改动

| 位置 | 改动 |
|---|---|
| `persona.py` | 删掉压制性措辞，换成「要不要分段发」一节：给出**值得拆 / 不值得拆**的判断标准，保留「不确定就只发一条」 |
| `persona.py` | 新增一组示例对话（加班到深夜），演示 `[SEP]` 的用法 —— **few-shot 比纯规则有效得多** |
| `__init__.py` | 自由聊天的指令从「想拆就拆」改成「可以自己判断要不要分成两三条」 |
| `__init__.py` | 间隔从固定 0.6s 改成 `_segment_delay()` = `random.uniform(0.5, 1.8)` |

### 18.4 实测发现的坑：模型不全用 `[SEP]`

第一次探针（5 条提问）：**3/5 用了 `[SEP]`，2/5 用的是空行**。

空行那两条没被拆开，结果变成「一条消息里夹一个大空隙」，看起来像排版错误。
第二次探针又发现一条用的是**单个换行**。

所以最终 `_split_reply()` 认三种分隔：

| 分隔符 | 规则 |
|---|---|
| `[SEP]` | 显式标记，直接拆 |
| **空行** | 模型最自然的断句方式，直接拆（多了靠封顶截住） |
| **单换行** | **仅 2~3 行时拆**；超过 3 行不拆 —— 那是在做分行排版，强拆会把封顶外的内容丢掉 |

段内残留的连续空行会压成单个换行（只在用了 `[SEP]` 的场景出现）。

### 18.5 效果

第二轮探针（5 条不同类型提问）：**2/5 自然分段**，其余一条说完。
分段的那些读起来确实更像真人：先一句短反应，再补一句解释。

### 18.6 没做的

- 没有做「打字中」状态（QQ 没有可靠的 typing 指示 API）
- 没有按段长度动态调整间隔（现在是统一随机区间）
- 主动说话（下一节再议）

---

## 19. 费用估算改成真实价（v2.5.1）

### 19.1 原来错在哪

`@Kei LLM` 的成本是 `prompt_tokens × 2.02 + completion_tokens × 3.02`（元/百万）。
三个问题叠在一起：

1. **2.02 / 3.02 是旧 DeepSeek V3 的价格**，当前 deepseek-flash 的输出价是 $1.20 ≈ 8.5 元
2. **完全没考虑缓存命中** —— 命中价只有未命中的 1/50
3. **没考虑峰谷价差** —— 高峰是低谷的 2 倍

实测一次请求（prompt 2873，其中命中 2688）：

```
旧算法：0.0058 元
真实：  0.0006 元      → 高估约 10 倍
```

### 19.2 官方价（2026-10 抓取，deepseek-flash，美元/百万 tokens）

| 项目 | 低谷 | 高峰 |
|---|---|---|
| 输入（缓存命中） | $0.003 | $0.006 |
| 输入（缓存未命中） | $0.15 | $0.30 |
| 输出 | $0.60 | $1.20 |

高峰 = UTC 周一至周五 `01:00-04:00`、`06:00-10:00`（北京时间 09-12、14-18）。
其余时间含周末为低谷，恰为高峰一半。

### 19.3 实现要点

**必须逐条计价**。`@Kei LLM` 显示的是「今日/昨日/累计」聚合值，
而峰谷价差 2 倍，拿聚合 token 数乘单一单价根本区分不了一个月里哪些请求在高峰。

新增 `llm_chat/pricing.py`：

| 函数 | 作用 |
|---|---|
| `is_peak(utc_dt)` | 判断某个 UTC 时刻是否高峰（窗口左闭右开、周末全低谷） |
| `row_cost(...)` | 单条记录计费；**旧数据没有缓存字段时兜底成全按未命中价** |
| `total_cost(rows)` | 把多条加起来，缺字段按 0 处理 |
| `format_cost(x)` | 小额多留几位小数，否则 ¥0.0006 显示成 ¥0.00 看不出差别 |

配套改动：
- `database.py::get_usage_rows(period)` 返回原始行（含 `created_at`），
  因为峰谷判断需要每条的时间；`created_at` 由 SQLite `CURRENT_TIMESTAMP` 写入，是 **UTC**
- `config.py` 新增 `llm_price_cache_hit`（0.043）和 `llm_price_offpeak_ratio`（0.5），
  `llm_price_prompt` 改 2.13（未命中高峰价）、`llm_price_completion` 改 8.52

### 19.4 实际影响

| 范围 | 旧算法 | 新算法 | 差异 |
|---|---|---|---|
| 今日 35 条 | ¥0.1630 | ¥0.112 | 1.5x |
| 累计 5853 条 | ¥17.23 | ¥13.72 | 1.3x |

**为什么整体只差 1.3~1.5 倍而不是 10 倍**：累计的 5853 条里绝大多数是
v2.4.0 之前写入的，**没有缓存字段**（两列都是 0），只能按未命中价算 ——
那些记录产生时的真实情况确实就是全价。差异集中在有缓存数据的新记录上。

重启到 v2.5.1 之后，所有新记录都会带缓存信息，显示成本会贴近真实值。

### 19.5 已知误差（无法消除）

- **中国法定节假日判断不了**：官方算低谷，我们会误按高峰 → 那几天高估 2 倍
- **汇率写死 7.1**：实际波动带来百分之几偏差
- 官方保留调价权，改价要手动覆盖 `.env`

测试：22 个新用例（峰谷边界、命中/未命中 50 倍、旧数据兜底、格式化）

---

## 20. 模型名修正 + 推理等级可配（v2.5.2）

### 20.1 确认当前路由到哪个模型

用户问「现在接的 API 会路由到最新的 DSV4.1-F1017 吗」。查证过程：

1. Kei 发的 model 名是 `deepseek-v4-flash`（config 默认值，`.env` 里那行是注释掉的）
2. 服务端 `/models` 现在只列两个：`deepseek-flash`、`deepseek-v4-pro`
3. 真发一次请求，**响应里的 `model` 被改写成 `deepseek-flash`**

对应官方脚注：旧名 `deepseek-v4-flash` / `deepseek-v4-flash-vision-exp` 仍被接受，
但都由 **DeepSeek-V4.1-Flash-1017** 提供服务，按 Flash 价计费。

**结论：确实路由到 V4.1-Flash-1017。** 但依赖退役别名不保险，所以把默认值改成了正式名。

⚠️ 顺带提醒：`/models` 里的 `deepseek-v4-pro` **不支持视觉**（识图会失效），
价格是 Flash 的 4.4 倍。别为了"更强"随手换过去。

### 20.2 推理等级：机制存在，但之前改不了

原来的情况：
- `client.chat(enable_thinking=False, thinking_effort="low")` —— 是**函数参数默认值**
- config / .env 里都没有对应字段，**想改只能动代码**
- 而且对话主路径（`@Kei` / 自由聊天）**根本没开 thinking**，
  所以推理等级对聊天完全不生效，只有记忆整理和人设学习（死代码）开着

官方文档（[Thinking Mode](https://api-docs.deepseek.com/guides/thinking_mode)）的关键事实：

| 事实 | 影响 |
|---|---|
| **thinking 默认开启**，默认等级 `high` | 不发 `thinking: disabled` 就关不掉 |
| **thinking 模式下不支持 temperature** | 开了 thinking，温度设置直接失效（不报错） |
| 只认 `low` / `high` / `max` | 其余写法要折算（minimal→low、medium→high、ultra→max） |
| 思考内容走 `reasoning_content` 字段 | 与 `content` 平级，**思考 token 计入输出额度** |

### 20.3 改动

| 文件 | 改动 |
|---|---|
| `config.py` | `deepseek_model` 默认改 `deepseek-flash`；`chat_temperature` 从写死的 property 改成 Field（`.env` 可覆盖）；新增 `llm_enable_thinking`(False) / `llm_thinking_effort`("low") |
| `client.py` | 新增 `normalize_effort()` 做等级归一化；新增 `_build_payload()` 把请求体组装抽出来（可脱网单测）；`chat()` 的两个 thinking 参数改成 `None` 时取 config；解析 `reasoning_content` 并在「只有思考没有正文」时打 WARNING |
| `tests/test_client_thinking.py` | 22 个用例：配置默认值、等级映射、请求体组装（含 Gemini 跳过） |

### 20.4 实测

关闭 thinking（默认）：

```
{"model": "deepseek-flash", "temperature": 0.7, "max_tokens": 512,
 "thinking": {"type": "disabled"}}
```

开启 thinking：

```
{"model": "deepseek-flash", "temperature": 0.7, "max_tokens": 512,
 "reasoning_effort": "high"}
```

复现「思考吃光额度」：

```
max_tokens=512, effort=low  → 思考 130 字符, content="9.8"        ✅
max_tokens=8,   effort=max  → 思考 33 字符,  content=""           ❌ 触发 WARNING
```

### 20.5 给用户的操作结论

- **想调温度**：必须保持 `LLM_ENABLE_THINKING=false`，否则温度无效
- **想开思考**：同时把 `max_tokens` 调到 1024 以上
- 角色扮演场景**不建议**开 thinking —— 会失去温度控制，而且慢、贵

---

## 21. DeepSeek 余额播报（v2.6.0）

### 21.1 能做与不能做

| 需求 | 结论 |
|---|---|
| 检测充值 / 赠送额度 | ✅ 可做，但**只能轮询** |
| 余额过低提醒 | ✅ |
| 「余额变动一瞬间被动收到」 | ❌ **做不到** |

官方 API 参考里只有一个读接口 `GET /user/balance`，**没有 webhook、没有订阅、没有事件流**。
余额变化是账单系统内部事件，外部只能去查。

但有个关键拆分：**必须轮询的只有「充值」和「赠送」**。
「消耗」不用轮询 —— 每次 LLM 调用的 `usage` 里就带精确 token 数，已经记在 `llm_token_usage`。
而充值/赠送恰好是最不着急的两件事。

### 21.2 与用户讨论后砍掉的部分

原本设计了「本地推算余额」（上次快照 − 本地累计估算花费）来把低余额提醒从 30 分钟压到准实时。
用户问「工作量大吗」，评估后是约 50 行、30~45 分钟 —— 但最终决定**不做**，
只保留「30 分钟轮询 + 自适应间隔」。

理由：估算误差来自计价模型（节假日、汇率），且只统计「我们自己」的消耗；
虽然设计上用「推算值只触发确认、不直接播报」规避了误报，但收益不抵复杂度。
自适应间隔已经能把「等充值」状态的发现延迟压到 60 秒。

### 21.3 最终实现

**核心** `monitor/balance.py`（436 行）：
`parse_balance_payload` / `fetch_balance` / `detect_events` / `format_alert_text` /
`poll_balance(bot, *, comment_fn=None)` / `needs_fast_poll`。
**播报旁白** `llm_chat/balance_comment.py`（223 行）：`build_messages` + `kei_balance_comment`。
**接线** `scheduler.py` 心跳 + `admin/commands.py` 的 `balance` 命令。测试 65 例（40 + 25）。

#### 三个关键设计

1. **首次启动不能报变化** —— 没有基线时会把当前余额误报成「刚充值了 32.25」。
   `detect_events(prev=None, ...)` 不产生 TOPUP/GRANT，但余额本身低于阈值时照报。
2. **低余额必须迟滞** —— `_low_armed` 跌破只报一次，回到阈值以上再重新武装。
   否则每轮轮询都重复播报，变成刷屏。
3. **心跳固定 60 秒 + 门控间隔** —— 真正打接口的频率由 `needs_fast_poll()` 决定
   （正常 1800s；**跌破第二档 ¥5** 才压到 60s）。好处是状态切换不用重新注册 APScheduler 任务。

#### 旁白的写法（可复用经验）

**只给事实和视角，不给情绪指令。** 对比：

| 写法 | 产出 |
|---|---|
| 「老师刚充钱，感谢他但按性格嘴硬」 | 「老师，感谢你为我充值。虽然我有点傲娇……」← 像客服 |
| 「你看了眼账户：充值额度多了 ¥100。总余额 ¥32→¥132。」+「（你合上账户页面，抬起头。）」 | 「（盯着屏幕愣了一下）诶？账户里怎么突然多了一百块……」 |

实测三句（真实调用）：

```
topup → （盯着屏幕愣了一下）诶？账户里怎么突然多了一百块……
grant → DeepSeek 官方突然送了 50 块额度……老师知道这件事吗？
low   → （叹气）余额只剩 8 块多了……老师，你是不是又忘了充值。
```

**「梁文锋」怎么处理**：用户希望幽默地感谢他，但写成指令就每句必塞。
最终把他的名字作为**事实**写进赠送事件的事实块（「DeepSeek 的创始人是梁文锋」），
实测约 2/3 能自然提到（「梁文锋先生倒是挺大方」），1/3 不提 —— 反而更像真人。

### 21.4 状态机演练（假 bot + 临时库，不碰 QQ）

| # | 场景 | 余额 | 动作 | 快速轮询 |
|---|---|---|---|---|
| 1 | 首次建基线 | 32.25 | 无播报 | False |
| 2 | 充值 +100 | 132.25 | @ + 「充值额度增加 ¥100.00，当前余额 ¥132.25。」+ 旁白 | False |
| 3 | 消耗 0.01 | 132.24 | 无播报 | False |
| 4 | 暴跌到 9.50 | 9.50 | @ + 「余额不足 ¥10.00，当前仅剩 ¥9.50」+ 旁白 | **True** |
| 5 | 继续跌到 9.40 | 9.40 | 无播报（迟滞生效） | True |
| 6 | 再充 100 | 109.40 | @ + 到账播报 + 旁白，重新武装 | False |
| 7 | 又跌到 8.00 | 8.00 | @ + 余额不足播报（第二次） | True |

共 8 条消息，@ 均指向 Sensei，旁白单独一条且不带 @。

### 21.5 配置

```bash
BALANCE_ALERT_ENABLED=true
BALANCE_ALERT_GROUP_IDS=1031343674   # 多个群用英文逗号分隔，如 795185048,1031343674
BALANCE_POLL_INTERVAL=1800
BALANCE_WAIT_POLL_INTERVAL=60
BALANCE_LOW_THRESHOLD=10
BALANCE_KEI_COMMENT=true
```

### 21.6 已知限制

- 只能看到**净变化**：两次轮询之间充了又花掉，只剩差额
- 分不清是谁充的（接口只有金额）
- 不支持「赠送额度过期」预警（文档没暴露过期时间）
- 只处理 CNY，USD 会被忽略
- 重启时若余额本就低于阈值，视为「已提醒过」，不会立刻重复播报

### 21.7 旁白支持分条（v2.6.1）

用户希望旁白能多说两句、并且像正常聊天那样分成两三条发出去。改动：

- 格式约束从「只输出一句话，不超过 40 字」改成「可以说一到三句，也可以分成两三条发（[SEP]，最多 3 条）」
- `kei_balance_comment()` 返回值 `str` → `list[str]`，分段直接复用聊天通道的 `_split_reply()`
  （`[SEP]` / 空行 / ≤3 行单换行，封顶 3 段），不再自己写一套拆分逻辑
- `_maybe_send_comment()` 逐条发送、间隔 `COMMENT_GAP_SECONDS=1.5s`；
  **兼容返回单条字符串**，老签名不会炸
- `_MAX_TOKENS` 120 → 200，单段截断上限 60 → 80 字

实测（真实调用）：

```
[topup] → 2 条
  1. （盯着屏幕看了两眼，又移开视线）账户里多了 100 块……是老师充的吧。
  2. 就算不充这么多，我也能好好工作的。不过……既然充了，那我就勉为其难地收下了。
[grant] → 1 条
  1. DeepSeek 居然白送了五十块……梁文锋先生还挺大方的嘛。
[low]   → 2 条
  1. はぁ……8.32 元。这个数字，怎么看都不太妙。
  2. 老师，我的账户余额快见底了哦。要充值的话，就趁现在。
```

测试 250 → 257（新增 5 个分段用例 + 2 个多条发送用例）。

---

## 22. 待优化：指令响应变慢（未排查）

> 2026-10-27 用户反馈，**等余额功能测完后处理**。

### 22.1 现象

`KEI ON` 以及其他指令发出后，Kei 的应答明显变慢。尚不确定是服务器/网络，还是自身代码。

**2026-10-27 用户确认：不是只有 LLM 指令慢，纯查询指令（status/list 这类不调 API 的）也慢。**
`KEI ON` 那种要等 API 的慢可以接受，纯查询也慢不能接受。

这条信息很关键 —— 纯查询指令几乎只有一次 SQLite 读，
它都慢说明问题不在模型侧，而在**事件循环被阻塞**或**消息投递链路**上。

### 22.2 首先要确定的一件事

**是「所有指令」都慢，还是「只有涉及 LLM 的」慢？**

| 指令 | 是否调 LLM | 若这类慢，指向 |
|---|---|---|
| `status` / `list` / `pixivlist` / `help` | ❌ 纯 DB | 事件循环被阻塞（SQLite 锁 / 同步 IO）← **已确认这类也慢** |
| `KEI ON` | ✅ 同步调一次 `请回复OK` 验证 | API 延迟，**或者这是设计如此** |
| `@Kei` 对话 | ✅ | API 延迟 / 上下文变长 / 分段错觉 |

### 22.3 候选原因（按可能性排序）

1. **API 侧延迟**：排队、网络、代理。日志里的 `耗时=` 字段能直接看出来
2. **`@Kei` 分段的错觉**（v2.5.0 起）：回复可能拆 2~3 条、间隔 0.5~1.8s，
   最后一条到达更晚 —— 但**第一条的延迟没变**。要分清「慢」还是「分多条」
3. **上下文变长**：persona 3064 + 长期记忆 1503 + 短期 10 条 ≈ 2900 prompt tokens，
   首 token 延迟与 prompt 长度正相关
4. **`KEI ON` 本身就要调一次 API**（`请回复OK`，max_tokens=8），必然 1~3 秒 —— 属于设计，不是退化
5. **新加的余额心跳**（v2.6.0）：每 60 秒一次 `needs_fast_poll()`（DB 读），
   每 30 分钟一次 HTTP（async，共用一个事件循环）
6. **SQLite 串行写**：余额快照、token 用量、监测去重都在写同一个库；
   若某次写持有锁，指令里的 DB 读要等

### 22.4 排查前必须先解决：**日志没有落盘**

现在 `bot.py` 没有配置文件日志，日志只打到控制台，而 `start.bat` 是用 VBS **隐藏窗口**启动的
—— 等于没有历史日志可选。所以「变慢」这件事现在无法回溯，只能现场抓。

**第一步应该是加文件日志**（`loguru` 的 `RotatingFileHandler`），否则后面所有测量都是盲的。

> 注：远程分支 `worktree-add-log-file` 里有一个现成的提交
> `01541e0 feat: 添加日志文件输出（RotatingFileHandler, 1MBx3）`，可以直接参考或挑拣。

### 22.5 建议的排查顺序

1. 加文件日志（含 `耗时=` 与时间戳），重启
2. 分别发：纯 DB 指令 → `KEI ON` → `@Kei 一句话`，各测 3 次，记录耗时
3. 若**纯 DB 指令也慢** → 查事件循环阻塞：SQLite 锁、同步 HTTP、Pillow 压缩、大查询
4. 若**只有 LLM 指令慢** → 对比日志里的 `耗时=` 历史，判断是 API 侧还是我们自己的上下文膨胀
5. 顺手量一下 `build_context()` 的耗时（纯 CPU 拼装）和 prompt token 数

### 22.6 已知的「不一定是问题」

- `KEI ON` 会先发一条「正在验证 API 连接...」，再调 API，再发结果 —— 天然分两段
- `@Kei` 回复可能分多条发送，最后一条看起来"迟"

---

## 23. 开启推理 + 放开回复长度（v2.7.0）

### 23.1 用户的诉求

想让 Kei「思考深一些」，每次也多说点，并且允许拆成好几条发出来。

### 23.2 关键约束：思考 token 和正文共用 max_tokens

这是这次改动里唯一会「悄悄坏掉」的地方 —— 开了 thinking 但没调大 `max_tokens`，
表现是**回复突然变空或变得极短**，且没有报错。

**第一次测（每档 1 次）得出的结论是错的**：当时看到 high 思考 179 字符 < low 536 字符，
还以为是档位映射反了。用户追问「为什么 high 比 low 少那么多」，重新每档跑 6 次才发现 ——
**那是单次采样的噪声**，方差大到能把规律完全盖住。

正式测量（同一句提问，每档 6 次，`max_tokens=2048`）：

| effort | 思考字符（中位） | 思考字符范围 | 输出 token（中位） | 耗时（中位） |
|---|---|---|---|---|
| low | ~113 | 23 – 201 | 110 | 3.0s |
| high | ~764 | 385 – 897 | 286 | 4.3s |
| **max** | **~1694** | 486 – 2695 | **579** | 5.9s |

规律单调：思考量约 **100 / 675 / 1620 字符**，耗时 **3.0 / 4.3 / 5.9 秒**。
`max` 档中位 579 输出 token 已经超过 512 —— **512 必被截断**。

**教训**：LLM 的输出长度是随机变量，同一 prompt 同参数下也能差 5 倍。
要比较两个配置的效果，**至少各跑 5~6 次看中位数**，单次对比只会得出随机结论。
这条对以后所有「调参后效果是否变好」的判断都适用。

### 23.3 改动

| 文件 | 改动 |
|---|---|
| `config.py` | 新增 `llm_chat_max_tokens`（默认 512，env `LLM_CHAT_MAX_TOKENS`） |
| `llm_chat/__init__.py` | `handle_llm_at` / `_flush_buffer` 改用该配置；`_auto_tidy_memories` 固定 `thinking_effort="low"` |
| `persona.py` | 「保持简短 1-3 句」→「2-4 句、别只丢一句『嗯』、但也别注水」；分段一节补「段落数是上限不是目标」 |
| `.env`（不入 git） | `LLM_ENABLE_THINKING=true`、`LLM_THINKING_EFFORT=high`、`LLM_CHAT_MAX_TOKENS=2048` |

**为什么整理任务固定 low**：`llm_thinking_effort` 是全局开关，如果它被设成 `max`，
记忆整理这种内部杂务也会跟着烧 900 token。显式钉死在 low。

### 23.4 实测效果（thinking=high, max_tokens=2048）

```
Q: 我今天加班到现在，好累，而且明天还要早起
   思考 118 字符 | 114 token | 1 条
   老师，你昨晚不是才说不会这样了吗？结果又加班到这么晚。这种事我说了几遍了，
   该睡就睡，别拖到明天早上起不来。

Q: 我最近在想要不要换个工作，但现在的工作也挺稳定的
   思考 288 字符 | 245 token | 2 条
   1. （放下手里的监测日志）想换工作的理由是什么？是干腻了，还是有什么忍不下去的地方？
   2. 稳定本身不是坏事，但要是每天靠着"还算稳定"硬撑，那也撑不了太久。老师，你先把理由
      说清楚，别一时兴起就递辞呈——这种时候冲动的代价，可不是靠一句不在乎就能补回来的。

Q: 帮我推荐一部适合周末看的动画吧
   思考 1231 字符 | 806 token | 2 条
   1. 周末看的？唔……既然你问了，我就勉强帮你挑一下吧。
   2. 想动脑子的话就看《玲音》……想轻松一点的话就选《电脑线圈》，节奏慢但这故事很扎实。
      别挑三拣四，先看完一部再来说感想。
```

比开思考前明显更有内容（会给理由、会追问、会推荐具体作品），而且仍然是她的语气。

### 23.5 代价（要提前知道）

- **更慢**：思考时间叠加在延迟上。用户本来就反馈「所有指令都慢」，这次会**更明显**
- **温度失效**：thinking 模式不支持 temperature，`CHAT_TEMPERATURE=0.7` 不再起作用
- **更贵**：思考 token 按输出价计费，`high` 档一次大约多 ¥0.002~0.006

### 23.6 如果觉得太慢

`.env` 里改一行即可回退：

```bash
LLM_ENABLE_THINKING=false    # 关掉思考，温度恢复生效，速度回到原样
# 或只降档
LLM_THINKING_EFFORT=low
```

### 23.7 low vs high 完整对比（18 次调用，3 类提问 × 每类 3 次）

| 指标 | low | high | 倍数 |
|---|---|---|---|
| 耗时（均值） | 3.3s | 4.2s | ×1.27 |
| 思考字符（均值） | 126 | 457 | ×3.6 |
| 输出 token（均值） | 129 | 267 | ×2.07 |
| 正文字符（均值） | 80 | 121 | ×1.5 |
| **单次成本** | **¥0.0009** | **¥0.0015** | ×1.64 |

按每天 50 次对话：**low ¥1.39/月，high ¥2.27/月** —— 差 9 毛，成本可以忽略。

**内容差距是明显的**（同一提问）：

```
【情绪支持】
low  1 条 80 字：はぁ…都这个点了，还明天早起。（叹气）算了，先别管别的了，去洗把脸，
                热好的牛奶在桌上。下次再这样我可不管了。
high 2 条 121 字：はぁ…又是这样。加班到这个点还想着早起，老师是打算把自己的运行时间表
                当成无限的吗？/ 现在都已经快十一点了，别再拖着。热水泡一下脚，手机放远点…

【日常推荐】
low  1 条：推荐《白箱》吧。老师说这是对你影响最深的动画…
high 3 条：推荐《Vivy》、想轻松就《星际牛仔》/「看完大概会有点想跟谁聊聊，那时候我姑且
          可以听你说两句」
```

high 的回复明显更具体（会给具体动作、会追问、会推荐具体作品并说明理由），
而且更常分段（2~3 条 vs 1~2 条）。

### 23.8 顺带发现并修掉的缺陷：复述用户原话

18 次采样里有 1 次（high 档，人生建议那题）模型输出的第一条是：

```
QQ823262716(朔夜時雨): 老师：我最近在想要不要换个工作，但现在的工作也挺稳定的
```

即把用户那句连同转写前缀一起抄了一遍再回答，上屏像她在自言自语地复读。

- **频率**：再跑 6+6 次（low/high）**0 命中**，说明是偶发（约 5~10%），不是 high 专属
- **修法**：`_split_reply()` 增加 `_TRANSCRIPT_LINE_RE`，丢掉形如 `QQ\d+(昵称):` 开头的分条
- **安全性**：只匹配带 QQ 前缀的整行；正常回复里出现「QQ」二字不受影响（有测试覆盖）
- 整条都是转写行时返回空列表，由上层跳过

---

## 24. thinking 泄漏到内部调用 + 指令闸门（v2.7.3）

### 24.1 事故：KEI ON 报「API 连接失败」

用户重启后 `@Kei KEI ON` 报错。根因是 **v2.7.0 的一处连带影响**：

那一版把 `client.chat()` 的 `enable_thinking` 默认值从 `False` 改成「取 config」，
于是**所有没显式传参的调用点都被 thinking 接管了**。而其中 6 个调用点的
`max_tokens` 很小 —— `KEI ON` 的连通性检查只有 **8 个 token**，思考一开口就吃光，
`content` 返回空串，于是走进「连接失败」分支。

实测（同一请求 × 8 次）：

| 写法 | content 为空 | 说明 |
|---|---|---|
| 继承 config（思考开） | **8/8** | 思考 14~25 字符就把 8 token 吃满 |
| 显式 `enable_thinking=False` | 0/8 | 正常返回 "OK" |

**教训**：把一个「默认关闭」的参数改成「默认继承全局开关」，
等于给所有既有调用点做了隐式行为变更。改默认值必须把所有调用点过一遍。

### 24.2 修复

| 调用点 | 处理 |
|---|---|
| `handle_kei_enable`（8 token） | 显式 `enable_thinking=False` |
| `handle_read` 第二处（512） | 同上 |
| `claude` 转述 ×2（200 / 512） | 同上 |
| `remind` 改写 / 确认语（60 / 100） | 同上 |
| 两条聊天路径 | 保持继承 config（这是唯一该思考的地方） |

顺带把 `KEI ON` 的失败提示改成带真实原因（原来只会说「请检查 API Key 和网络」）：
```
❌ DEEPSEEK API 连接失败。
原因：接口有响应，但返回内容为空
未开启 LLM 功能。
```

### 24.3 加了两道源码级守卫

这类回归靠人记不住，所以都用测试钉死：

| 测试 | 检查什么 |
|---|---|
| `tests/test_thinking_scoping.py` | 除两条聊天路径外，每个 `llm_client.chat(...)` 都必须显式写 `enable_thinking=`。新增调用点漏写就红 |
| `tests/test_command_bypass.py` | `COMMAND_PREFIXES` 必须与各插件注册的指令**完全一致**（多一个少一个都红） |

### 24.4 指令闸门：指令绝不进 LLM

用户提出「`@Kei` 指令应该先匹配指令、完全不管 LLM」。

**原本的行为其实已经是这样**：命令是 priority 3~5，结尾 `finish()` 抛
`FinishedException` 会立刻停止事件传播，priority 6 的 LLM 处理器根本不会跑。

但那是「靠每个分支都记得 finish」的隐式保证。现在在 `_llm_on_rule` 里加了显式判据：

```python
def _looks_like_command(text) -> bool:
    return any(low.startswith(p.lower()) for p in COMMAND_PREFIXES)
```

`COMMAND_PREFIXES` 共 23 条，覆盖 admin / llm_chat / agent 三个插件的全部指令。

**已知的边界**：`startswith` 是前缀匹配不是单词边界，所以 `statusbar` 会被当成
`status` 指令（这是各插件原有的口径，闸门与之一致，没有引入新问题）。

### 24.5 测试增量

267 → **317**（+32 指令闸门 +14 thinking 作用域 + 4 转写行等）

---

## 25. 「只有 SnowLuma 起来了」（v2.7.4）

### 25.1 现象

2026-11-08 重启电脑后重新启动 Kei，**只有 SnowLuma 起来，bot.py 没起来**。

### 25.2 根因：PID 被系统复用

`data/.pid` 里存的是 **28936**（2026-10-30 那次启动留下的，关机时没清理）。
重启后 Windows 把这个号码分配给了 **Chrome**（13:12 启动）。

旧的双开检测：

```python
handle = ctypes.windll.kernel32.OpenProcess(0x0400, False, int(old_pid))
if handle:                      # 只看「这个号码能不能打开」
    print("Kei 已在运行中，拒绝重复启动")
    sys.exit(1)
```

Chrome 占着 28936 → `OpenProcess` 成功 → bot.py 认为自己在重复启动，直接退出。
SnowLuma 是 `start.bat` 里另一段逻辑启动的，不经过这个检查，所以照常起来。

**这是「只认号码、不认身份」的典型 bug。** PID 复用是 Windows 正常行为，
任何用 pid 文件做单实例控制的地方都必须校验进程身份。

### 25.3 修复

```python
def _pid_is_running_python(pid) -> bool:
    handle = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle: return False
    QueryFullProcessImageNameW(handle, 0, buf, byref(size))
    return _is_python_exe(buf.value)      # "python" in basename
```

号码被非 python 进程占用 → 视为残留，打印「清理残留的 .pid（28936 已不是本程序的进程）」
然后正常启动。

### 25.4 现场处理

```bash
# 删掉残留 pid（bot.py 现在也会自己清理）
rm data/.pid
# 用与 start.bat 相同的隐藏方式启动
wscript.exe  →  cmd /c cd bot && .venv\Scripts\python.exe bot.py
```

验证：PID 22184 起来、8081 监听、`.pid` 写入 22184、
`127.0.0.1:9830 → 127.0.0.1:8080` 与 SnowLuma 建立 WS 连接。

> 注意 `.venv\Scripts\python.exe` 会再拉起基础解释器，所以任务管理器里
> 看到**两个 python 进程**是正常的（venv 转发器 + 真正的解释器），不是重复启动。

### 25.5 测试

`tests/test_pid_check.py` 16 例：
- `_is_python_exe` 认 python / 拒绝 chrome、node、非 exe、空值
- `_pid_is_running_python`: 自己 True、非法 PID False
- **模拟 PID 复用**：进程活着但映像名不是 python → 判定残留

> 测试里不能写 `import bot` —— 会解析到 `bot/` 包而不是入口脚本，
> 必须用 `importlib.util.spec_from_file_location` 按路径加载 `bot/bot.py`。

测试：317 → **333 passed**

---

## 26. 「所有指令都慢」第一轮实测（v2.7.5）

### 26.1 先装上眼睛：日志落盘 + 两个探针

之前 bot 是 VBS 隐藏窗口启动的，**控制台日志等于没有**，出问题只能靠外部日志拼时间线。
v2.7.5 补上三样东西（都在 `bot.py`，不碰业务逻辑）：

| 组件 | 作用 |
|---|---|
| `_setup_logging()` | 日志写入 `data/logs/bot.log`（5 MB 轮转、保留 3 份、后台线程） |
| `_setup_latency_probe()` | 每个事件进入 NoneBot 时记一条 `[latency] recv`，带 monotonic 时间 |
| `_setup_loop_watchdog()` | 每 200 ms 心跳，实际间隔超出预期 300 ms 就打 `[watchdog] 事件循环卡顿 N ms` |

⚠️ **NoneBot 的 logger 是 loguru**，不是标准库 logging。
第一次写成 `logger.addHandler(RotatingFileHandler(...))` 直接抛 AttributeError，
被 `except` 吞掉，结果文件建出来是 0 字节。loguru 要用 `logger.add(path, rotation=...)`。

### 26.2 实测结论（2026-11-11 23:16）

同一个 `@Kei status` 连发 5 次，从 bot.log 拆出三段耗时：

| # | 接收 → 分发 | 分发 → 完成（含发送） |
|---|---|---|
| 1 | 95 ms | **1341 ms** |
| 2 | 88 ms | **1329 ms** |
| 3 | 15 ms | **1499 ms** |
| 4 | 22 ms | **535 ms** |
| 5 | 5 ms | **504 ms** |

**分发很快（5~95 ms），时间几乎全在"处理到完成"这一段** —— 而 `handle_status` 本身
只有一次数据库查询（实测 0.47 ms）+ 字符串拼接。所以慢的不是逻辑，是那一步 `await` 发送。

### 26.3 各环节耗时对照

| 环节 | 实测 |
|---|---|
| SnowLuma 只读接口（`get_status` / `get_login_info`） | 1 ~ 2 ms |
| SnowLuma **发送**消息（`send_private_msg`，不经 NoneBot） | **243 ~ 291 ms** |
| 数据库 `list_targets()` | 0.47 ms |
| NoneBot 事件分发 | 5 ~ 95 ms |
| **命令总耗时** | **504 ~ 1499 ms** |

结论：**发送本身就是 250 ms 量级的操作**（QQ hook 写消息 + 等 QQ 确认），
但实测的 0.5~1.5 s 是基线的 2~6 倍，说明中间还有额外等待，来源尚未确定。

### 26.4 已排除的方向

- ❌ 不是 SnowLuma 服务端处理慢（只读动作 1~2 ms）
- ❌ 不是数据库慢（亚毫秒）
- ❌ 不是指令处理逻辑慢（纯字符串拼接）
- ❌ 不是同步 HTTP（`client.py` 用 `httpx.AsyncClient`；斗鱼/B站/Pixiv 全是 async）
- ❌ 不是"日志空白"：那只是 await 期间没日志，等于事件循环卡住

### 26.5 下一轮要看什么

重启后 `bot.log` 里会出现 `[watchdog]` 行（只在卡顿时打）。三种可能：

1. **有 watchdog 报警** → 事件循环被同步代码占住，按报警时间点抓元凶
2. **没有 watchdog 报警**，但 send 仍然 >500 ms → 额外延迟在 SL 的发送队列里
   （多发并发时排队；Pixiv 推送这种大消息会顶住后面的小消息）
3. 两者都有 → 分别处理

### 26.6 顺带确认的负载事实

启用的监测目标 99 个，其中 **Pixiv 订阅 86 个**；bot 进程累计 CPU 550 秒 / 运行 1.2 小时
（约 12% 占用）。这个负载水平对"能不能及时响应命令"是有影响的，后续要一起看。

---

## 27. 「所有指令都慢」根因找到了：httpx 每次重建 SSL 上下文（v2.7.6）

### 27.1 怎么抓到的

v2.7.5 装上日志和 watchdog 后，实测数据很明确：

```
@Kei status × 5 次
  接收 → 分发      5 ~ 95 ms      ← 很快
  分发 → 完成     504 ~ 1499 ms   ← 全在这里

watchdog 报警 18 次，卡顿 847 ~ 5191 ms
```

`handle_status` 本身只有一次数据库查询（0.47 ms）+ 拼接字符串，所以慢的不是逻辑。
接着用 `py-spy record` 采 20 秒，结果**96.9% 的 CPU 时间**落在同一条调用链上：

```
create_default_context  (ssl.py:707)
  ← create_ssl_context
    ← AsyncHTTPTransport.__init__
```

### 27.2 量化

```
ssl.create_default_context()                    32 ms
ssl.create_default_context(cafile=certifi...)  393 ms   ← 读 CA 包是大头
httpx.AsyncHTTPTransport()                     416 ms   ← 内部就这么建
httpx.AsyncClient(trust_env=False)             386 ms   ← 1 个 transport
httpx.AsyncClient()                           1522 ms   ← 2~4 个 transport
```

而 `AsyncHTTPTransport.__init__` **是同步执行的** —— 建 client 的那一瞬间
事件循环整个停住。项目里有 **17 处** `AsyncClient(...)`，每次 HTTP 请求都新建一个：
B站动态 2、B站直播 3、斗鱼 5、Pixiv 3、media 1、wbi 1、balance 1、LLM 1。

于是每轮轮询都在"建 client → 卡 1.5 秒 → 发请求"循环，命令自然一起被拖慢。
监视目标 99 个（Pixiv 86 个），轮询频繁，卡顿就连续不断。

### 27.3 修法

只缓存 SSL 上下文，**不改调用方结构**：

```python
# bot/utils/http.py
def ssl_context() -> ssl.SSLContext:      # 首次构建约 400 ms，之后为 0
    ...
def new_client(**kwargs) -> httpx.AsyncClient:
    kwargs.setdefault("verify", ssl_context())
    return httpx.AsyncClient(**kwargs)
```

17 处 `AsyncClient(` / `httpx.AsyncClient(` 全换成 `new_client(`，
其余写法（`async with ... as client`、timeout、proxy）原样保留。

**效果**：

| | 修复前 | 修复后 |
|---|---|---|
| 构造一个 client | 1531 ms | **0 ms** |
| 全量测试 | 36.4 s | **6.5 s** |

（测试也降速 6 倍，因为测试里同样在大量新建 client —— 这是修复有效的旁证。）

### 27.4 防复发

`tests/test_http_client.py`：
- `ssl_context()` 必须返回同一个对象
- `new_client()` 必须把共享上下文传给 httpx
- 全仓库扫描：**除 `utils/http.py` 外，任何地方再出现 `httpx.AsyncClient(` 都会红**

### 27.5 还剩的空间（本轮没做）

现在仍是「每请求一个 client」，每次新建 TCP/TLS 连接（这部分是异步的，不阻塞循环，
但多花几百毫秒）。要再快可以全局复用**一个** `AsyncClient`，代价是要处理生命周期
和"LLM 需要不同代理"这类差异。先解决阻塞，连接复用留作后续。

### 27.6 下次再查「卡在哪一行」：py-spy 用法（工具本身没留）

py-spy 是排查这次问题时装的，**用完已卸载**（它只是开发期工具，不该躺在 venv 里）。
需要时重装一条命令：

    .venv\Scripts\python.exe -m pip install py-spy

用法（这次就是这么找到根因的）：

    # 1. 先确认哪个 PID 是真正的解释器
    #    .venv\Scripts\python.exe 只是转发器，CPU 为 0、只有 1 个线程，抓它会报
    #    "Failed to find python version from target process"
    Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
      Where-Object { $_.CommandLine -like '*bot.py*' } |
      ForEach-Object { "{0}  线程 {1}" -f $_.ProcessId, (Get-Process -Id $_.ProcessId).Threads.Count }

    # 2. 抓某一瞬间所有线程的调用栈（看"现在卡在哪"）
    .venv\Scripts\py-spy.exe dump --pid <真解释器PID> --nonblocking

    # 3. 采一段时间看 CPU 花在哪（看"一直在干什么"）
    .venv\Scripts\py-spy.exe record --pid <PID> --duration 20 --rate 100 ^
        --format speedscope --output %TEMP%\profile.json --nonblocking

`speedscope` 格式是 JSON，可以直接用 Python 统计栈顶热点（数 `profiles[0].samples`
里每个栈顶帧出现的次数），不必打开可视化网站。

**这次的经验**：`dump` 抓到的常常是"空闲"（主线程等在 IocpProactor 上），
因为卡顿是间歇性的；真正定位靠的是 `record` —— 它显示 96.9% 的采样都落在
`create_default_context ← AsyncHTTPTransport.__init__`，一眼就看出是建 client 太贵。

**注意**：抓栈前先看 `data/logs/bot.log` 里的 `[watchdog]` 行，确认卡顿时间点和持续时长，
再去对照 `dump`/`record`，比盲抓高效得多。

## 28. 余额播报同时发到多个群（v2.7.7）

用户要求：`795185048` 之外，`1031343674` 也要收余额播报。

### 28.1 配置从「一个群」改成「一串群」

`BALANCE_ALERT_GROUP_ID`（int）→ `BALANCE_ALERT_GROUP_IDS`（英文逗号分隔的**字符串**）。

**为什么不是 `list[int]`**：pydantic-settings 对复杂类型会先按 JSON 解析，
`.env` 里写 `795185048,1031343674` 会直接抛
`SettingsError: error parsing value for field "..."`，**整个进程起不来**。
实测加 `@field_validator(mode="before")` 也没用 —— 异常发生在校验之前。
所以字段存 `str`，由 `config.balance_alert_groups` 属性解析：

- 中文逗号、多余空格、混写都认
- 空项 / 非数字 / 非正数跳过
- 重复项去重，**顺序保持配置里的顺序**（也就是发送顺序）

写错一项只会少发一个群，不会让播报整体失效。

### 28.2 编排层改动

- `_send_alert_to_groups()`：固定文本每群各发一份；单群发送异常只记 error 日志，
  **继续发下一个群** —— 一个群被禁言不该让另一个群也收不到。
- `_send_comments_to_groups()`：逐群调 `_maybe_send_comment(..., group_id)`。
- `CommentFn` 签名从 `(kind, amount, balance)` 扩成
  `(kind, amount, balance, group_id)` —— **不得不改**：KEI ON 是
  `llm_enabled_{group_id}` 按群存的，不带群号就没法判断「这个群要不要跟话」。
  `kei_balance_comment()` 本来就有 `group_id` 参数，直接兼容。
- 低余额的 `_low_armed` / `_low_alerted` 保持**全局**：多群只是投递面更广，
  事件还是同一个，不会重复武装，也不会每个群各报一轮。
- `@Kei balance` 与启动日志里的「播报群」现在显示逗号分隔的列表。

### 28.3 测试

- 新增 `TestMultipleGroups`（3 例）：每群各发一份 / 一群失败不拖累另一群 /
  旁白按群独立判断（A 群说话、B 群沉默）
- 新增 `TestAlertGroupsConfig`（2 例）：解析容错、空配置
- 新增 **autouse fixture `_pin_alert_groups`**，把播报群钉成 `1000000001`。
  这一步是被真实失败逼出来的：本机 `.env` 改成两个群后，那些断言
  `len(bot.sent) == 1` 的老用例全红了 —— 因为配置来自环境，而不是测试自己。

  **教训**：只要断言涉及「发了几条消息」，就不能让测试读本机 `.env`，
  必须在 fixture 里钉死相关配置。

### 28.4 升级注意

旧键 `BALANCE_ALERT_GROUP_ID` 不再被读取，`extra="ignore"` 会**静默**忽略它 ——
升级后不改 `.env` 的话播报会掉到默认值 `1031343674`（只发那一个群）。
本机 `.env` 已改成 `BALANCE_ALERT_GROUP_IDS=795185048,1031343674`。

## 29. 低余额再加一档 ¥5（v2.7.8）

### 29.1 需求与取舍

原话（m01648）：「增设一档 低于5元再播报一次」。

只在**判定层**加一个阈值，不引入新的状态机类型 —— 两档各自独立的 `_armed` / `_alerted`，
结构与第一档完全同构。这样做的代价只有两个新字段，收益是重启推导、重新武装、
多群投递这些既有逻辑一行都不用改。

配置：`BALANCE_CRITICAL_THRESHOLD=5`（元，浮点），默认值写在 `config.py`，
不写 `.env` 也能用。

### 29.2 判定顺序（`detect_events`）

```
TOPUP → GRANT → 不可用=LOW → CRITICAL → LOW
```

- **CRITICAL 在 LOW 之前判定**，命中后把 `low_reported` 置真 ——
  一次从 50 掉到 3 只发**一条**（¥5 那条，因为更严重），不会连发两条。
- `is_available=false` 仍是只报一条 LOW，没让 CRITICAL 插手。

### 29.3 状态

| 状态 | 负责 | 重新武装条件 |
|---|---|---|
| `_low_armed` / `_low_alerted` | ¥10 档 | `total >= BALANCE_LOW_THRESHOLD` |
| `_critical_armed` / `_critical_alerted` | ¥5 档 | `total >= BALANCE_CRITICAL_THRESHOLD` |

- `_init_state_from_db()` 两档**分别**按最后快照推导：7 块重启 ⇒ ¥10 档算已提醒、¥5 档仍武装。
- `_apply_snapshot_to_state()` 只重新武装「回到的那一档」：3 → 6 只重新武装 ¥5 档，
  ¥10 档不动（6 块依旧算低余额，没必要再喊一次）。
- `poll_balance()` 命中 CRITICAL 时**同时**把 ¥10 档标成已提醒 ——
  否则下一轮 `4 < 10` 会补发一条「不足 ¥10」，两档就变成连续刷屏。

### 29.4 文案

| 事件 | 固定文本 |
|---|---|
| 第一档 | `DeepSeek 账户余额不足 ¥10.00，当前仅剩 ¥8.32，请及时充值。` |
| 第二档 | `DeepSeek 账户余额不足 ¥5.00，当前仅剩 ¥3.20，请立即充值。` |

措辞刻意不同（「及时」vs「立即」），群友看到两条能分辨哪条更急。

旁白（`balance_comment.py`）的 critical 事实块：
`…总余额只剩 ¥3.20，已经跌破 ¥5.00 这条线了 —— 比上次提醒时更少。`
舞台指示：`（你看着几乎见底的余额，手停在键盘上。）`
阈值缺省按 kind 取，critical 用 `config.balance_critical_threshold`。

### 29.5 测试

- `TestDetectEvents` +4：CRITICAL 武装/未武装、一次跨两档只报 CRITICAL、
  7 块只报 LOW、不传第二档阈值时与旧单档行为一致。
- `TestFormatAlertText.test_critical_text`：阈值取第二档、措辞「请立即充值」。
- `TestPollBalance` +2：完整序列 8.32→LOW、3.20→CRITICAL（不重复）、充到 6 只武装 ¥5 档、
  4.0 再报一次；重启快照 7 块 → 首轮不播、跌破 5 只报 CRITICAL。
- `test_balance_comment.py`：critical 事实块、critical 阈值默认值，
  并把三处 `("topup","grant","low")` 遍历扩到四个 kind。
- 全量：**354 passed, 2 skipped**。

### 29.6 升级注意

- `.env` 新增 `BALANCE_CRITICAL_THRESHOLD=5`；不写就用默认 5.0。
- 重启首轮只建基线；若重启时余额已低于 5，按 DB 快照推导为「已提醒」，不会补播。

## 30. 快速轮询只对第二档生效（v2.7.9）

### 30.1 改了什么

`needs_fast_poll()` 原来判 `_low_alerted and _last_total < BALANCE_LOW_THRESHOLD` ——
**跌破 ¥10 就压到 60 秒**。现在只判 `_last_total < BALANCE_CRITICAL_THRESHOLD`：

| 余额 | 轮询间隔 |
|---|---|
| ≥ ¥10 | 1800s |
| ¥5 ~ ¥10 | **1800s**（原来这里是 60s） |
| < ¥5 | 60s |

### 30.2 为什么

- 第一档只是「余额不多了」的提醒，离见底还有几块钱，一分钟内充不光 ——
  每分钟打一次接口纯属白花请求（99 个监控目标已经在轮询，能省则省）。
- 第二档才是真盯着到账：这时用户大概率正在充值，60 秒才能尽早播报「充值额度增加」。
- 顺带的好处：判定不再依赖 `_low_alerted`，只看余额本身；
  重启后由 DB 快照还原的 `_last_total` 直接生效，不需要「提醒过」这个前提。

### 30.3 副作用

- ¥10 档播报后下一次检查要等 30 分钟；如果这半小时内直接掉破 ¥5，
  CRITICAL 最多会晚 30 分钟才发。用户明确接受这个折中。
- 跌破 ¥5 后若充值回到 ¥5 以上（比如 6 块），`needs_fast_poll()` 立刻回到 False，
  间隔恢复 30 分钟 —— 不会因为「刚充完还有 6 块」继续每分钟打接口。

### 30.4 测试

- `TestNeedsFastPoll`：8 块 → False、3 块 → True、100 块 → False、清库 → False；
  `test_reset_clears_memory_state` 改用 3 块。
- `test_two_tiers_alert_in_sequence` 在 8.32 / 3.20 / 6.0 / 4.0 四个点各断言一次间隔状态。
- `test_low_alerted_once_and_fast_poll` 改名 `test_low_alerted_once_and_still_slow_poll`，
  断言 8.32 报 LOW 之后 `needs_fast_poll()` 是 **False**。
- 全量：**355 passed, 2 skipped**。

## 31. pixivlist 每页 50 + 重复订阅确认（v2.7.10）

### 31.1 每页 20 → 50

`PIXIV_LIST_PAGE_SIZE = 50`。原来 20 是订阅数只有几十时的保守值，现在实际 100 个左右，
20/页 要翻 5 页、每次发 5 条合并转发；50/页 把 100 个压成 2 条。

`paginate_pixiv()` 是纯函数，本次只动常量与测试期望值（`tests/test_pixiv_illust.py:338`
按 120 个 → 3 页、100 个 → 2 页重算）。排序仍是 `id` 升序，分页边界不漂移。

### 31.2 「重复订阅会怎么样」——库层面不可能有第二行

用户问的是：同一个画师被加了两次，会不会推两遍？

答案是**不会，而且不是靠业务代码兜住的**：`monitor_targets` 上有
`UNIQUE(group_id, platform, target_id)`，`add_target()` 走
`ON CONFLICT(...) DO UPDATE SET target_name=COALESCE(NULLIF(excluded.target_name,''), monitor_targets.target_name), enabled=1`。
同群同平台同 ID 再 add 只是一次 UPDATE —— 重新启用、刷新显示名，行数不变。

| 场景 | 结果 |
|---|---|
| 同群重复 add | 一行，`enabled=1`，显示名刷新；提示「本来就在订阅里，没有重复添加」 |
| remove 之后 add | 复用旧行（`remove_target` 是软删除 `enabled=0`），提示「已重新启用之前的订阅」 |
| 两个群各 add 一次 | 两行（唯一键含 `group_id`，跨群订阅是有意的） |
| 显示名解析失败传空串 | `COALESCE(NULLIF(...))` 保住旧名字 |

下游也天然去重：`pushed_items` 主键含 `group_id` + 内容 id，`INSERT OR IGNORE`；
调度任务 id 是 `f"{platform}/{target_id}/{group_id}"` 且 `replace_existing=True`，
同一个目标无论 add 几次都只有一个轮询任务。

### 31.3 顺手修掉的真实缺陷：UPSERT 之后 `cur.lastrowid` 是错的

`add_target()` 原来返回 `cur.lastrowid`，但 SQLite 的 `ON CONFLICT DO UPDATE`
**不会**更新 `last_insert_rowid()` —— 它还是本连接上一次 INSERT 的值。

实测：先插 A(rid=1)、再插 B(rid=2)，然后 upsert A → `cur.lastrowid` 是 **2**。
重复添加一个已存在、且期间插过别的目标时，`update_target_name(rid, ...)`
会把 **B 的名字改掉**，A 保留旧显示名。这会把数据写坏，不是理论问题。

修法：插入后按唯一键回查一次 id，返回真实行号（查不到返回 0）；同时新增
`find_target(group_id, platform, target_id)`（**含软删除行**），`handle_add` 用它分三种回话。

`tests/test_target_dedup.py` 锁死：重复 add 只有一行 / 返回自己的 id 而不是上一次的 /
软删除后重新启用保留旧名 / 空名不覆盖 / 跨群两行。

### 31.4 测试

- `TestPixivListPagination`：默认页大小 50；120 个 → 3 页、尾页 (101,120)；
  100 个 → 2 页、end=100；越界页码仍报 pages=3、total=120。
- `tests/test_target_dedup.py` 8 例。
- 全量：**363 passed, 2 skipped**。

## 32. 重启后 Pixiv 重推旧作品：去重记录被清理（v2.7.11）

### 32.1 事故

2026-11-23 12:00:22 重启（PID 36196，v2.7.10）。一分钟后群里连续收到 7 条 Pixiv 合并转发，
每条 3 个作品，全是画师几个月甚至几年前发布的作品。

日志顺序说明了一切：

| 时刻 | 日志 |
|---|---|
| 12:00:22 | `清理了 1981 条过期推送记录` |
| 12:00:55 ~ 12:01:44 | `推送 Pixiv [3806145] 3 条` … 共 7 个画师 |

### 32.2 根因

两个前提叠在一起：

1. `start()` 每次启动都执行 `cleanup_old_pushed(days=30)`，删掉 30 天前的 `pushed_items`。
2. `ajax/user/{uid}/profile/top` 返回的**不是近期作品**：实测 7 个画师的作品时间跨度
   2014-03 ~ 2026-11（某个画师 48 件作品横跨两年）。它更像「主页作品集」。

`_sync_pixiv_new_items()` 当时只判断两件事：该目标有没有推送记录、每条作品有没有被标记过。
记录被清理后，那些旧作品重新满足 `is_new`；而 `has_pushed_items()` 仍为 True（还有别的记录），
于是它们进了候选，按 `PIXIV_BACKLOG_LIMIT = 3` 每轮推 3 条。89 个订阅里 51 个有记录，
叠加起来就是刷屏。**而且每个清理周期、每次重启都会重演。**

### 32.3 修法：发布时间水位线

新增 `pixiv_watermarks` 表：

| 列 | 说明 |
|---|---|
| `group_id` / `target_id` | 按群存（推送与 `KEI ON` 都是按群的） |
| `last_pub_ts` | 该群在这个画师身上见过的最大 `createDate` |
| `updated_at` | 最后更新时间 |

`_sync_pixiv_new_items()` 改成：

```text
水位线为 0  → 全部静默标记 + 写水位线 + 返回 []
有新作品    → 只保留 pub_ts > 水位线的，超过 3 条仍截断
```

三个细节：

- **水位线只增不减**（SQL 用 `MAX(...)`）：`profile/top` 的返回顺序偶尔会变，
  拿更旧的数据覆盖会让推过的作品再进一次候选。
- **首次订阅与老库升级走同一分支**：水位线为 0 就是「没有基线」，静默建立即可。
  升级后第一次轮询不会补推，代价是个别刚发布的作品会被吞掉一条 —— 比刷屏好。
- **按群存**顺便修掉一个旧缺陷：`has_pushed_items(platform, target_id)` 不分群，
  同一个画师在新群首次订阅时会被当成「老目标」，把 3 条旧作推到新群。

`remove_target()` 在「所有群都已移除」时一并删掉该画师的水位线，否则重新订阅后
会沿用旧基线，订阅期间发布的作品一条都推不出来。

### 32.4 为什么不用「N 天内的作品才算新」

按 `createDate` 做时间窗口也能挡住旧作，但会把「停机超过 N 天期间的更新」全部吞掉。
水位线没有这个问题：停机一周，水位线还停在停机前，期间的作品仍算新（最多补 3 条）。

### 32.5 测试

`tests/test_pixiv_illust.py`：

- `TestSyncPolicy` 6 例：首次静默并写水位线 / 水位线之后的正常推送 / 超过 3 条截断 /
  少量直通 / **去重记录被删光后旧作不重推（本次事故的回归测试）** / 同画师新群首次订阅静默。
- `TestWatermarkStorage` 2 例：只增不减、无记录返回 0。
- 全量：**367 passed, 2 skipped**。

## 33. v2.7.12 — 第一批低风险修复（2026-12-14）

来自 Gemini 的 P0/P1/P2 建议核对。只实施第一批低风险项；直播状态区分、Pixiv 重排和
共享 HTTP 连接池留到第二批。

### 33.1 @Kei 先发回复、后提取记忆

`handle_llm_at` 原先在发送前 `await extract_and_save(...)`。提取会额外打一次非思考 LLM 调用
（`max_tokens=256`），用户要等这次调用结束才能看到回复；`_maybe_trigger_tidy` 本身只是
`create_task`，不是延迟来源。

新增 `_deliver_llm_at_reply()`：发送循环用 `try/finally` 包住，发送完成后在 `finish()` 之前
提取记忆。某段发送失败时仍会尝试提取；提取自身的异常单独捕获，不会盖住发送异常。
`_maybe_trigger_tidy` 保持不动。

`tests/test_llm_at_reply_order.py` 2 例：正常时顺序为 send → extract；发送抛错时仍执行 extract。

### 33.2 斗鱼解析完成态

旧逻辑在 `fetch()` 成功后只要 `_display_id` / `_real_room_id` 都为 `None` 就调用
`_resolve_real_room_id()`。当目标本来就是真实 room_id 且没有 vipId 时，解析结束后两个字段
依然都是 `None`，于是每次成功拿到开播数据都会多抓一次房间网页；`get_display_name()` 里也有
同样的重复解析。

现在：

- 两个 ID 字段和 `_resolution_done` 移入 `__init__`。
- 页面请求加 `raise_for_status()`；只有 HTTP 成功且正则解析出 `real_id` 后才置
  `_resolution_done=True`。确认目标就是真实 room_id、没有 vipId 也属于解析完成。
- 网络/HTTP 错误、页面结构无法解析时保持 `False`，后续轮询可以重试。
- 正向解析出的 `real_id` 也保存在实例上；`fetch()`、`get_display_name()` 都以完成态为准。

`tests/test_douyu_live.py` 新增 3 例：连续两次 fetch 只抓一次网页；页面 HTTP 503 不置完成态、
下次会重试；连续两次 `get_display_name()` 也只解析一次。

### 33.3 Token 用量日期窗口

`llm_token_usage.created_at` 由 SQLite `CURRENT_TIMESTAMP` 写成 UTC，旧查询却用
`date(created_at)=北京日期` 过滤；北京时间 00:00–08:00 这段会查错「今日/昨日」，
同时影响 `get_usage_rows()` 的逐条计价。

新增 `_beijing_day_utc_bounds(days_ago, now_cst=None)`，返回与 SQLite 时间字符串同格式的
UTC 半开区间 `[start, end)`；`get_usage_today()`、`get_usage_yesterday()`、
`get_usage_rows("today"/"yesterday")` 全部改用它，查询条件改为
`created_at >= ? AND created_at < ?`。

`tests/test_usage_cache.py` 删除了原来的 `datetime('now','localtime')` 绕过语句
（旧测试用它规避本地日期 filter），并新增 2 例：

- 固定北京时间 2026-12-15 01:00（UTC 12-14 17:00），验证今天的 UTC 区间是
  `[12-14 16:00, 12-15 16:00)`，昨天为前一天同窗口；
- 写入跨北京日界四条记录，验证今日/昨日聚合和 `get_usage_rows()` 都只取落在窗口内的行。

### 33.4 小修

- `handle_read` 的 `memory.mark_spoke()` 移到 `finish()` 之前（`finish()` 会抛
  `FinishedException`，原位置永远执行不到）。
- 余额指令的文案不再写「低于阈值」，改为动态显示「低于严重阈值
  ¥{config.balance_critical_threshold} 后 {config.balance_wait_poll_interval} 秒」。
- `handle_sensei` 的 Pixiv 分页说明从「每页20」改为「每页50」，与
  `PIXIV_LIST_PAGE_SIZE=50` 一致。

### 33.5 测试

全量：**374 passed, 2 skipped**。

## 34. v2.8.0 — @Kei Claude → @Kei Gemini（Antigravity 桌面端）

用户决定替换现有的 `@Kei Claude` 指令：命令改名为 `@Kei Gemini`，首次调用时在
Antigravity 桌面 App 中新建一条与 Gemini 的对话，之后一直复用同一条对话，
并在 Antigravity 界面里直接浏览对话内容（且支持本机操控，后续单独配置专用沙箱 Project）。
第二批任务（直播失败识别、Pixiv 重排、HTTP 连接池）保持延后。

原因：本机 `claude` CLI 是 Claude Code 2.1.296 的壳，但配置实际指向
`api.deepseek.com`，`opus[1m]` 映射为 DeepSeek V4 Pro——名为“问 Claude”，实际仍是
DeepSeek。用户希望改成真正的 Gemini，并让对话在 Antigravity 中可见。

### 34.1 实施摘要（2026-12-14）

- **POC 验证通过**（会话 `be0c4f0a-bd2c-4475-ad4b-724df58273a2`）：
  - 扫描 `daemon/hub_*.json` + PID/映像校验可精准发现活跃 `language_server.exe`；
  - `agentapi new-conversation --model=gemini-4-hydrogen-medium` 实测路由到 `gemini-4-hydrogen-medium`（Hydrogen 中）且桌面侧栏可见；
  - 续聊普通 `agentapi send-message` 成功唤醒同一会话并保留跨轮记忆；
  - 官方 `ConversationService/GetConversation`（`trust_env=False`）可查存在（404）与 `RUN_STATE_IDLE/RUNNING`，无需直接读 `conversation_summaries.db`；
  - 工具调用轮 `transcript.jsonl` 为 `PLANNER_RESPONSE(tool_calls)` → `GENERIC(工具输出)` → `PLANNER_RESPONSE(最终回复)`，超时可识别 `pending_tools` 提示桌面端审批。
- **新增客户端**：`bot/plugins/agent/antigravity_gemini.py`（Hub 发现、`ConversationService`、参数数组调用 `agentapi`、`transcript.jsonl` 解析、全局 `Semaphore(1)` 串行、`data/kei_gemini/session.json` 持久化、`reset` 显式重建；绝不记录 CSRF token）。
- **配置项**（`bot/config.py` / `bot/.env.example`）：`ANTIGRAVITY_SANDBOX_DIR`（默认 `H:\Agent\Project\Project_Kei\Gemini`，自动匹配 Antigravity 已注册 Project 的 `projectId`）、`ANTIGRAVITY_PROJECT_ID`（未注册时回退 `outside-of-project`）、`ANTIGRAVITY_MODEL`（默认 `gemini-4-hydrogen-medium`）、`ANTIGRAVITY_TITLE`（默认 `Kei × Gemini`）、`ANTIGRAVITY_TIMEOUT`（默认 `300`）。
- **指令与人设**：
  - `bot/plugins/agent/__init__.py`：`claude_cmd` → `gemini_cmd`（含 `@Kei Gemini reset`），Kei 向 Gemini 转述时保持严肃认真高效并原样附带 `【老师原话】`，向老师汇报时带一点傲娇；`_seed_kei_claude_memory()` → `_seed_kei_gemini_memory()`；
  - `bot/plugins/llm_chat/persona.py`：移除全部 Claude 设定，改为 Gemini 搭档与 `@Kei Gemini` 联络约束，并明确「大部分情况下认真高效，只有和老师相处时才流露撒娇、傲娇与老妈子式操心」；
  - `bot/plugins/llm_chat/__init__.py`：`COMMAND_PREFIXES` 与 `handle_sensei` 同步替换为 `Gemini`。
- **生产库记忆清理**：按安全流程在线备份至 `_backup/db_before_claude_memory_removal_20261214_232507.sqlite3` 并归档原文后，删除涉及 Claude 的 3 条旧记忆（`[9]`、`[13]`、`[19]`，34 → 31 条，残留 0 条）。旧 `data/kei_claude/` 保留不动；`.gitignore` 新增 `Gemini/` 忽略沙箱目录。
- **测试**：更新 `test_command_bypass.py` / `test_help_lists.py`，新增 `tests/test_antigravity_gemini.py`（27 例）；全量 **401 passed, 2 skipped**，4 插件真 `nonebot.init()` 冒烟通过。

详细设计、POC 记录与验收清单见 [`GEMINI_COMMAND_MIGRATION.md`](GEMINI_COMMAND_MIGRATION.md)。

## 35. v2.8.1 — 直播失败状态隔离 + Pixiv 动态间隔重排（2026-12-15）

第二批前两项优化落地（共享 HTTP 连接池继续单独观察）：

### 35.1 直播源「抓取失败 vs 确认下播」区分

- **根因**：`BilibiliLive.fetch()` 和 `DouyuLive.fetch()` 遇到网络超时、HTTP 错误、`code != 0` 或空响应时与「确认未开播」一样返回 `[]`，导致开播期间短时波动超过 2 轮（1 分钟）就被 `LiveStatusTracker` 误判下播，恢复后重复推送开播提醒。
- **改法（fail-closed，零破坏兼容）**：
  - `SourceBase.__init__` 新增 `self.last_fetch_ok: bool = False`；
  - `BilibiliLive.fetch()` 与 `DouyuLive.fetch()` 入口先重置 `False`，仅在拿到完整合法响应（B站 HTTP 200 且 `code == 0` 且含 `live_status`；斗鱼官方 betard 合法 JSON 且含 `show_status`）后才置 `True`；
  - 保留异常时 `fetch() == []` 的既有契约（不破坏 `test_douyu_live.py`）；
  - `scheduler.poll_source()` 在 `not items` 时仅当 `source.last_fetch_ok` 为 `True` 才调 `tracker.check_and_update(is_living=False)`。
- **测试**：新增 `tests/test_live_fetch_status.py`（6 例），覆盖 B站/斗鱼异常 fail-closed 重置、`poll_source` 连续 3 次失败不触发误下播重推、确认下播后再次开播正常推送。

### 35.2 `reload_targets()` 动态同步已有 Pixiv 任务间隔

- `reload_targets()` 在 Pixiv 订阅数变动导致 `pixiv_interval_for(pixiv_count)` 变化时，对已有 Pixiv 任务调用 `scheduler.modify_job(job_id, trigger=IntervalTrigger(...), next_run_time=old_next)`，避免 `reschedule_job()` 重置 `next_run_time` 导致任务重新挤在同一时刻触发。
- `tests/test_pixiv_illust.py` 新增 `TestReloadReschedulesPixivInterval`（用真实 `AsyncIOScheduler` 验证 60→10 订阅增删时老任务间隔 300→360→300 同步变化、原错峰时间纹丝不动、且不碰 B站与 `daily_*` 任务）。
- 全量：**408 passed, 2 skipped**，4 插件真 `nonebot.init()` 冒烟通过。

## 36. v2.8.2 — 思考空正文兜底 + Sensei 敏感度与人设微调 + 关闭群聊读图（2026-12-16）

- **思考空正文分流与一次兜底重试**（`client.py`）：日志补打 `finish_reason`，区分真正 `length` 截断与 `deepseek-flash` 偶发思考后返回空正文；非 `length` 且无 `tool_calls` 的空正文在记完本次用量后自动以 `enable_thinking=False` 重试一次（尊重重试后的 `[PASS]`，防死循环）。
- **自由聊天对 Sensei 敏感度提升 + 可观测日志**（`llm_chat/__init__.py`、`persona.py`）：`_flush_buffer()` 尾部指令精简为 3 条短规则，区分 Sensei 高敏感度与普通群友默认沉默；补齐 `[free_chat]` 沉默/过滤/发送失败及后台刷新 task 异常回调日志。
- **人设微调**（`persona.py`）：去硬性 `2-4 句` 框框改为按语境自然把握篇幅；合并放宽括号描写（允许偶尔轻度动作/心理/神态，要求克制频率）；补全 Pixiv 监测职责并减少语气词固定起手。
- **关闭群聊图片视觉解析**（`utils.py`、`llm_chat/__init__.py`、`persona.py`）：`extract_text()` 忽略 `image` 段，纯图/表情包静默跳过不再触发 LLM 与 `get_msg`，图文混发仅保留文字；对话入口停传 `images`（保留底层 `extract_images` 与 `build_context` 接口可随时恢复）。
- **测试**：`test_client_thinking.py` 新增 5 例、`tests/test_extract_text.py` 新增 5 例；全量 **418 passed, 2 skipped**，4 插件真 `nonebot.init()` 冒烟通过。

## 37. v2.8.3 — 共享 HTTP 连接池 + 转发解析收紧 + 托盘日志统一与细节加固（2026-12-16）

- **共享 HTTP 连接池**（`utils/http.py`、`bot.py`）：按事件循环与 `(proxy, trust_env, follow_redirects)` 复用 `httpx.AsyncClient`（`keepalive_expiry=45s`）；每次借出前通过 `urllib.request.getproxies()`（实测 `0.012 ms`）比对系统代理指纹，Clash 运行中开关或换端口自动重建并异步关闭旧池；挂载无状态 CookiePolicy（忽略 `Set-Cookie`，防跨请求串 Cookie）；退出时 `on_shutdown` 调 `close_pooled_clients()` 清理。实测直连 B站 `nav` 热连接均耗时 `69.4 ms → 35.0 ms`（约 2× 提速）。
- **收紧 `get_forward_text()` 冗余 `get_msg` RPC**（`llm_chat/utils.py`）：核对 `bot.log` / SnowLuma 真实样本确认合并转发以 `[forward:id=...]` 到达，改为仅在非普通段（`json`/`xml`/`node`/`forward` 等）、空段或文本含「聊天记录/合并」时才走 `get_msg` 兜底，普通消息不再每条多打一次 `get_msg`。
- **托盘日志统一与轻量加固**：`tray.py` 改用 `nonebot.logger` 进入 `bot.log`；`_SEEN_MSG_IDS` 改为 `OrderedDict` FIFO 淘汰；`_renumber_memories()` 原子提交 `sqlite_sequence`；`bot.py` watchdog 保存 task 引用并在退出时取消；`agent._parse_time()` 补 `0..23` 范围校验防非法小时抛 `ValueError`。
- **测试**：`test_http_client.py` 新增 5 例、`tests/test_forward_and_dedup.py` 新增 7 例；全量 **430 passed, 2 skipped**，4 插件真 `nonebot.init()` 冒烟 + 2 小时实机稳跑验证通过。

## 38. v2.9.0 — 自然语言 Function Calling 10 工具接入 + 自由聊与满容短期记忆修复（2026-12-17）

- **自然语言工具调用底座**（`llm_chat/tools.py`、`llm_chat/client.py`、`llm_chat/__init__.py`）：新增可扩展 Function Calling 注册表（`ToolSpec` / `ToolContext` / `ToolResult`），支持两类输出模式（`direct` 直接回复与 `relay` 回灌 Kei 润色转述）和双层 `sensei_only` 权限硬隔离（schema 按发言人过滤 + 执行前二次拦截）；同时完整保留全部显式 `@Kei` 指令及 `KEI OFF` 离线可用性。
- **接入 10 项自然语言工具**（分 3 批落地并完成 DeepSeek 实机 18/18 意图路由验证）：
  - 基础与 Agent：`show_help`（公开直出）、`ask_gemini`（仅 Sensei，复用 Antigravity 单会话通道且避免重复写入当前消息）、`set_reminder`（公开回灌，确认与到点提醒双 `@` 发言人）；
  - 状态与查询：`get_status`（公开直出）、`get_balance`（仅 Sensei 回灌）、`get_llm_usage`（仅 Sensei 回灌）、`list_monitors`（公开直出，扁平单层合并转发且支持 `all_pages=True` 依次发完 Pixiv 分页）；
  - 定时与写操作：`set_daily_schedule`（公开回灌，支持 `exact` 原文直发与 `kei:` 每日到点现炒双模式及关闭）、`add_monitor`（公开回灌，严格要求纯数字 ID）、`remember_fact`（仅 Sensei 回灌）。
- **工具回灌前缀缓存优化**（`llm_chat/client.py`、`llm_chat/__init__.py`）：新增 `tool_choice` 参数支持，回灌第 2 轮调用传入 `tools=tools, tool_choice="none"` 保持前缀一致，实测 DeepSeek 第 2 轮缓存命中率从 `0%` 提升至 `91.3%`。
- **修复两个潜伏历史 bug**：
  - 拆分 `_llm_enabled_rule` 专供不带 `@` 的 `free_chat`，修复自由聊下以 `kei` / `Kei` / `llm` / `gemini` / `help` 等英文指令前缀开头被静默丢弃的问题（`@Kei` 入口仍保留 `_llm_on_rule` 显式指令硬闸门）；
  - 修复 `memory._insert_sorted()` 在定长 `deque(maxlen=20)` 满容时乱序调用 `dq.insert()` 抛 `IndexError: deque already at its maximum size` 导致 `_flush_buffer` 崩溃吞消息的问题，并补齐 `add_message` 对 `ev_time <= 0` 的兜底时间。
- **测试**：新增 `tests/test_llm_tools.py` 及多组回归用例；全量 **459 passed, 2 skipped**，4 插件真 `nonebot.init()` 加载与实机联调通过。

## 39. v2.10.0 — DeepSeek / Gemini API 双供应商自动切换 + Gemini 4 深度适配（2026-12-17）

- **双供应商无缝切换**（`config.py`、`llm_chat/database.py`、`llm_chat/pricing.py`、`llm_chat/__init__.py`、`admin/commands.py`、`llm_chat/tools.py`、`monitor/scheduler.py`）：
  - 保留原有 DeepSeek 接口、峰谷计价与余额播报 100% 不变；
  - 新增 `GEMINI_FREE_TIER`、`GEMINI_MONTHLY_BUDGET`、`GEMINI_PRICE_*` 可选覆盖项与主流 Gemini 模型内置参考价目表（默认 `gemini-4-hydrogen`，无 DeepSeek 峰谷半价）；
  - `llm_token_usage` 查询支持按 `model_prefix`（`deepseek` / `gemini`）分流统计今日/昨日/本月/累计，互不串账；
  - 切到 `LLM_PROVIDER=gemini` 时，`@Kei LLM` / `get_llm_usage` 自动只查 Gemini 用量、`@Kei balance` / `get_balance` 自动切换为 Gemini 本地月度账务与限额说明、`@Kei status` 新增展示当前 `对话引擎`、调度器自动跳过 DeepSeek 余额轮询；切回 `deepseek` 后全部自动恢复。
- **Gemini 4 OpenAI 兼容层实机深度适配**（`llm_chat/client.py`、`llm_chat/__init__.py`、`llm_chat/persona.py`）：
  - 新增 `normalize_messages_for_gemini()`，合并开头连续 `role="system"` 块并将时间分隔符与末尾指令转为 `role="user"`（纯 system 请求转为 user），彻底修复 Gemini OpenAI 兼容层覆盖前序 `PERSONA_PROMPT` 与长期记忆的问题；
  - 按 Gemini 4 实测约束适配 `reasoning_effort`（Gemini 4 最低档为 `low`，Gemini 2.5 关闭发 `none`），短任务自动抬高下限 `max_tokens >= 512`；
  - 兼容读取 `prompt_tokens_details.cached_tokens`，并按 `total_tokens - prompt_tokens - completion_tokens` 补齐隐含思考 token 至计费输出与日志（`completion=可见+think=思考`）；
  - 识别 `HTTP 429` 限流与 `HTTP 402` 预充余额不足；Gemini 若因思考吃光 `max_tokens`（`finish_reason="length"` 空正文）且档位高于 `low`，自动降档 `low` 重试一次兜底；
  - 放宽记忆整理（`2048`）与工具二轮回灌（`1024`）输出预算；移除 `persona.py` 中 DeepSeek 硬编码并微调语气词提示。
- **测试**：新增 `tests/test_gemini_provider.py`，更新 `test_client_thinking.py` / `test_llm_tools.py`；全量 **471 passed, 2 skipped**，完成 `gemini-4-hydrogen` 四档实机压测与 QQ 群联调验收。

## 40. v2.10.1 — 抬高 Gemini 3/4 最小输出预算下限与 `ask_gemini` 转述上限（2026-12-17）

- 修复实机联调发现的问题：带完整人设+记忆的 ~5000 prompt 下，`gemini-4-hydrogen` 在 `low` 档仍可能消耗 `474~512` 思考 token，导致 `run_gemini_task` 转述步（原 `max_tokens=512`）撞 `finish_reason="length"` 空正文并退回原样透传 Gemini 原文。
- 将 `client.py` 中 Gemini 3/4 非 `none` 档全局最小 `max_tokens` 下限从 `512` 抬高至 `1024`，并将 `agent/__init__.py` 中 `run_gemini_task` 转述前/后预算放宽至 `1024` / `1536`。
- 全量测试 **471 passed, 2 skipped**，QQ 群实机转述验证通过。
