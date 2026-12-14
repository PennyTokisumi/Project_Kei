# @Kei Claude → @Kei Gemini（Antigravity 桌面端）迁移说明

> 日期：2026-12-14  
> 基线：`v2.7.12`（提交 `c925c68`，tag `v2.7.12`）  
> 状态：**POC 已验证，生产代码已实施（`v2.7.13`）**。  
> 读者：项目维护者与后续编码代理。

### POC 实测与落地记录（2026-12-14）

- **POC 会话**：`be0c4f0a-bd2c-4475-ad4b-724df58273a2`（标题 `Kei × Gemini POC`，`projectId=outside-of-project`）。
- **验证结果**：
  1. 活跃 Hub 发现：扫描 `daemon/hub_*.json` + 核验 PID 存活且映像名含 `language_server`，从 16 个文件（15 个过期）中精准定位活跃实例。
  2. 首轮 `agentapi new-conversation` 返回顶层可见会话（`parentConversationId=""`，`ListConversations` 可见）；传 `--model=gemini-4-hydrogen-medium` 实测路由至 `gemini-4-hydrogen-medium`（Hydrogen 中）。
  3. 续聊普通 `agentapi send-message`（无 `--as-user`）成功唤醒同一会话并保留跨轮记忆（第 2 轮记住暗号 `4242`，第 3 轮准确复述），未创建第二条会话。
  4. 状态校验改走官方 Connect HTTP+JSON `ConversationService/GetConversation`（`trust_env=False` 直连本机）：可准确读取 `RUN_STATE_RUNNING` / `RUN_STATE_IDLE`，不存在的 UUID 返回 HTTP 404，无需读内部 `conversation_summaries.db`。
  5. 操控版多步工具调用实测：`step 5` 为带 `tool_calls` 的 `PLANNER_RESPONSE`、`step 6` 为 `GENERIC` 工具输出、`step 7` 为无 `tool_calls` 的最终 `PLANNER_RESPONSE`。若卡在桌面端审批超时，可识别 `pending_tools` 给出精准提示。
- **落地配置默认值**（均可在 `.env` 覆盖）：
  - `ANTIGRAVITY_PROJECT_ID=outside-of-project`（后续建好 Kei 专用沙箱 Project 后改此项即可）
  - `ANTIGRAVITY_MODEL=gemini-4-hydrogen-medium`
  - `ANTIGRAVITY_TITLE=Kei × Gemini`
  - `ANTIGRAVITY_TIMEOUT=300`
- **记忆与人设**：按用户要求删除 `data/db.sqlite3` 中涉及 Claude 的 3 条旧记忆（`[9]`、`[13]`、`[19]`，已备份至 `_backup/db_before_claude_memory_removal_20261214_232507.sqlite3`），清空 `persona.py` 中所有 Claude 设定并替换为 Gemini，新增 `_seed_kei_gemini_memory()`。旧 `data/kei_claude/` 完整保留未删。

## 0. 一句话目标

把现有的 `@Kei Claude <任务>` 替换为 `@Kei Gemini <任务>`：第一次调用时在 **Antigravity 桌面 App** 中创建一条 Kei 与 Gemini 的对话；之后所有调用都沿用同一个 conversation ID；老师可以在 Antigravity 界面直接打开这条对话浏览全部内容；QQ 群里仍由 Kei 转述 Gemini 的回答。

## 1. 用户要求（硬性）

1. **替换**现有 `@Kei Claude`，不是新增一个并存的指令。
2. 第一次使用时在 Antigravity 中新建一条和 Gemini 的对话。
3. 之后的调用都在**同一条对话**里继续，不能每轮新建。
4. 老师可以直接在 Antigravity 桌面 App 中浏览这条对话。
5. 不改 Kei 平时聊天的主模型：当前 `LLM_PROVIDER=deepseek`，主聊天继续走 DeepSeek。
6. 不打断第二批任务（直播失败识别、Pixiv 重排、HTTP 连接池）；它们不在本次范围内。
7. 按项目约定更新文档、测试和版本号；**不要 tag / push，除非用户明确要求**。

## 2. 前因后果

现有 `@Kei Claude` 的实现位于 [bot/plugins/agent/__init__.py](bot/plugins/agent/__init__.py)。它做的是：

1. Kei 用自己的 LLM 把老师的任务改写成对 Claude 说的话；
2. 发一条过渡语到群里；
3. 调用本机 `claude` CLI（`claude -p ...`，持久会话用 `--session-id` / `--resume`）；
4. 再用 Kei 的 LLM 把 Claude 的回复转述给老师。

但本机当前实际安装的是 **Claude Code 2.1.296 的 CLI 壳**，配置在 `~/.claude/settings.json` 中：

- `ANTHROPIC_BASE_URL` 指向 `https://api.deepseek.com`；
- 当前 `model` 使用 `opus[1m]`，映射到 `deepseek-v4-pro[1M]`；
- `sonnet` / `haiku` / 子代理模型映射到 `deepseek-v4-flash`；
- 认证用的是 DeepSeek 的 token。

所以旧指令名为“去问 Claude 先生”，实际是启动一个 **由 DeepSeek 驱动的 Claude Code 壳**。用户希望改成真正与 Gemini 对话，并且对话内容可以在 Antigravity 里直接查看。

旧指令的角色设定也直接写了这件事：

- [bot/plugins/llm_chat/persona.py](bot/plugins/llm_chat/persona.py)：“可以和 Claude 对话……只能在 Sensei 明确使用 @Kei Claude 指令时，才能和 Claude 对话”。
- [bot/plugins/agent/__init__.py](bot/plugins/agent/__init__.py) 中的 `_CLAUDE_PREAMBLE`、`_TRANSITIONS`、`_append_kei_claude_log` 都假定对方是 Claude。
- 启动时的 `_seed_kei_claude_memory()` 会写入一条锁定记忆，内容是“我是由 Sensei 和 Claude 一起创造的。Claude 是我的搭档……复杂的事情我会请教他。”

## 3. 当前代码中需要替换的部分

### 3.1 指令注册与处理

- `claude_cmd = on_message(rule=to_me() & Rule(_claude_rule) & Rule(_llm_on_rule), priority=3, block=True)`
- 规则：`.lower().startswith("claude")`，所以大小写均可。
- 要求：@ 机器人、该群 `KEI ON`、发送者必须是 Sensei（`SENSEI_QQ`）。
- 依赖：Kei 的 LLM 必须可用（用于改写 + 转述）。
- 指令处理函数：`handle_claude_cmd`。
- 指令守卫：[bot/plugins/llm_chat/__init__.py](bot/plugins/llm_chat/__init__.py) 的 `COMMAND_PREFIXES` 中有 `"Claude"`；LLM 会跳过以这些前缀开头的消息。

### 3.2 会话与提示词

- 会话文件：`data/kei_claude/session.json`（全局单例），另追加 `data/kei_claude/chat.md`。
- CLI 调用包装：`_call_claude()`，有 `asyncio.Semaphore(1)`，超时 90 秒。
- 主流程中的两次 LLM 调用：第一次改写任务，第二次生成 QQ 群的转述；均显式 `enable_thinking=False`。
- 写回短期记忆时用 `[Claude回复]` 作为前缀。
- `_MAX_TOOL_RESULT_CHARS = 4000`，最终回复超过 2000 字会截断。
- 启动时 `_seed_kei_claude_memory()` 的 seed 键是 `Claude`，见上。

### 3.3 帮助、测试、文档

- `sensei` 隐藏指令清单里有 `Claude`（`handle_sensei`）。
- [tests/test_help_lists.py](tests/test_help_lists.py)：`SENSEI_ONLY` 包含 `Claude`。
- [tests/test_command_bypass.py](tests/test_command_bypass.py)：参数化用例包含 `Claude 帮我看看` / `claude 帮我看看`；`COMMAND_PREFIXES` 一致性测试会检查旧前缀不能残留、新前缀不能漏。
- [README.md](README.md)、[CLAUDE.md](CLAUDE.md)、[DEEPSEEK.md](DEEPSEEK.md) 中都有 Claude 指令 / Claude CLI 的说明。
- 旧的 `data/kei_claude/` 是用户数据，**不要删除**；新的对话数据另用新目录，例如 `data/kei_gemini/`。

### 3.4 相关 LLM 供应配置

- `LLM_PROVIDER=deepseek`，`GEMINI_API_KEY` 已在 `.env` 中配置，但不要因此改走 Gemini API；本次要求是 **在 Antigravity 中产生可浏览的对话**。
- Kei 的改写和转述继续使用现有 `LLMClient` / DeepSeek。

## 4. 本机 Antigravity 现状（2026-12-14 只读探测）

这部分是实施依据，但**不是稳定 API 承诺**。App 升级后可能变化；出问题要给出清晰报错，不要静默换成别的东西。

### 4.1 安装与运行

- 安装目录：`%LOCALAPPDATA%\Programs\antigravity`（Antigravity 桌面 App，版本文件 `44.9.1`）。
- 当前机器上 Antigravity 正在运行，且已登录。
- 其语言服务器：`%LOCALAPPDATA%\Programs\antigravity\resources\bin\language_server.exe`；探测时版本 `2.40.0`。
- 语言服务器进程示例参数：`--standalone ... --subclient_type hub ... --https_server_port 0 --http_server_port 0 --app_data_dir antigravity ...`
- 安装目录内有 `%LOCALAPPDATA%\Programs\antigravity\resources\bin\language_server.exe`，也有用户目录下包装脚本 `%USERPROFILE%\.gemini\antigravity\bin\agentapi.bat`。
- **`agy` 独立 CLI 不在 PATH 中**，也未在常见位置找到（当前机器没有 CLI 安装）。

### 4.2 agentapi 子命令

直接执行 `language_server.exe agentapi ...`（包装脚本等价）：

- `new-conversation [--model=<flash_lite|flash|pro|model_id>] [--title=<title>] [--profile=<profile>] <prompt>`
- `send-message [--title=<title>] [--as-user [--model=...]] <recipient_id> <content>`
- `get-conversation-metadata <conversation_id>`

`new-conversation` 的帮助示例包含 `--model=pro`、自定义 title、profile。**尚未在本次调查中实际创建新对话**。

### 4.3 发现运行中的实例

`%USERPROFILE%\.gemini\antigravity\daemon\hub_*.json` 里有正在运行的 hub 信息，字段包括：

- `pid`
- `httpsPort`
- `httpPort`
- `lsVersion`
- `csrfToken`

实测要点：

- 使用 **`httpPort`**：设置 `ANTIGRAVITY_LS_ADDRESS=http://127.0.0.1:<httpPort>` 和 `ANTIGRAVITY_CSRF_TOKEN=<csrfToken>`。
- 使用 `httpsPort` 连接会失败（探测时返回 TLS / 连接被关闭类错误），不要用。
- hub 文件可能留下历史记录；调用前应选最新、与当前活动语言服务器/PID/端口匹配的实例并做健康检查。
- **不要把 CSRF token 写日志、贴进群或提交进仓库。**
- 直接调用语言服务器 exe 的 `agentapi` 子命令可避免 `.bat` 在 Windows 下的参数/引号问题；使用参数数组，不要 `shell=True`。

### 4.4 已验证的只读调用

用上述环境变量调用 `agentapi get-conversation-metadata <已有 conversation-id>` 成功，返回的元数据里可看到 conversation id、workspaceUris、projectId 等。

### 4.5 `--as-user` 限制

外部进程调用 `send-message --as-user ...` 时被拒绝：

`--as-user can only be used by a sidecar, such as a scheduled automation`

含义：

- 通过 `new-conversation` 发出的首条消息会以 **USER_INPUT** 身份进入会话；
- 之后由外部进程用普通 `send-message` 发出的消息会以 **SYSTEM / agent 消息**身份进入；
- 如果要求后续消息在界面里也显示为用户消息，需要真正的 Antigravity sidecar（见 §9），本方案第一版不做，不要尝试伪造/绕过 sidecar 校验。

另外，对不存在的任意 UUID 调用普通 `send-message` 也返回了成功响应，所以**不能拿 send-message 是否成功来判断会话是否存在**；发消息前要用 `get-conversation-metadata` 检查目标会话。

### 4.6 桌面 App 的存储位置

- 会话索引数据库：`%USERPROFILE%\.gemini\antigravity\conversation_summaries.db`（桌面 App 侧栏读它）。可只读查询 `conversation_summaries`，其中能看到 `conversation_id`、`project_id`、`status`（例如 `CASCADE_RUN_STATUS_RUNNING` / `CASCADE_RUN_STATUS_IDLE`）、`workspace_uris`、`last_user_input_*` 等字段。
- 每个会话的正文：
  - `%USERPROFILE%\.gemini\antigravity\brain\<conversation-id>\.system_generated\logs\transcript.jsonl`
  - 同目录下的 `transcript_full.jsonl`

实测的 transcript 规律（只读观察，不是稳定契约）：

- 每行一条 JSON 记录，包含 `step_index`、`source`、`type`、`status`、`created_at`，部分记录带 `content` / `model` / `thinking` / `tool_calls` 等。
- `type` 见过 `USER_INPUT`、`SYSTEM_MESSAGE`、`PLANNER_RESPONSE`、`GENERIC`、`ERROR_MESSAGE`。
- `source` 见过 `USER_EXPLICIT`、`SYSTEM`、`MODEL`。
- `status` 见过 `DONE`、`RUNNING`、`ERROR`。
- 在已有会话里，system 消息之后确实会出现模型响应；但新方案必须用 POC 再确认一次。
- `conversation_summaries.db` 中 `app_data_dir` 用于区分桌面 App / CLI；桌面 App 的值是 `antigravity`。

### 4.7 尚未验证、必须在 POC 中确认的事

以下都是当前方案的关键假设，**未创建新对话、未发送过新消息**：

1. 外部进程能否直接调用 `new-conversation` 并创建 **桌面 App 可见**的会话（可能需要 `ANTIGRAVITY_PROJECT_ID`，sidecar 文档要求设置 projectId）。
2. 创建后返回的 conversation id 在 UI、metadata、transcript 、summaries 中是否一致。
3. 普通 `send-message` 发出的 SYSTEM/agent 消息是否会触发 Gemini 回复。
4. 如何从 transcript / summaries 稳定判断“这一轮结束”和取到最后一条最终回答（而不是中间工具输出或旧消息）。
5. App 重启、端口/token 变化、会话被删除后如何继续。
6. 在选定的 project 中 Gemini 是否可能调用工具、是否需要用户批准而卡住。

### 4.8 官方参考

- [Sidecars — agentapi 与 projectId](https://antigravity.google/docs/sidecars/)
- [Antigravity CLI headless mode](https://antigravity.google/docs/cli/headless/)
- [CLI 与 IDE/桌面 App 会话不互通的说明](https://discuss.ai.google.dev/t/why-dont-ide-desktop-and-cli-web-share-sessions/201201/2)

> 选择桌面 App agentapi 的原因：官方 `agy` CLI 的会话与桌面 App 的会话存储不同；CLI 的可见性/续聊无法满足“让老师在桌面 App 里直接浏览”的要求。本次不要用 CLI 替代。

## 5. 建议方案与默认决定

这些是推荐默认值；若用户没有另行指定，实施者按此执行，并在回复中明确说明采用了这些默认。

1. **集成方式**：调用当前运行的桌面 App 的语言服务器 `agentapi`，不安装/不调用 `agy` CLI，不调用 Gemini API 作为本命令的后端。
2. **指令**：替换为 `@Kei Gemini <任务>`。保持 `startswith` 大小写不敏感；去掉 Claude 指令。权限保持仅 Sensei、且该群 `KEI ON`；priority=3、`block=True`。
3. **全局单会话**：整个机器人只保存一个 conversation ID（按用户要求“之后的对话都在这一个对话中”）。不要按群拆分。
4. **会话持久化**：新建 `data/kei_gemini/session.json`（或 settings 表的专用 key），保存 `conversation_id`、`title`、`project_id`、可选 `model`、`created_at`、`message_count` 等。旧的 `data/kei_claude/` 原样保留，不迁移不删除。
5. **项目**：先用 `outside-of-project` 做 POC；不要把普通聊天默认放进 `Project_KEI` 或 `Project_Gemini`，避免 Gemini 读写那些目录。如果 `new-conversation` 强制要求有效项目，请老师在 Antigravity 里建一个专用的空项目，并让实现者只读取它的 projectId。
6. **模型**：首选不传 `--model`，使用 Antigravity 当前的默认模型；如需固定，再加配置项，不要硬编码某个 Gemini 版本号。
7. **对话标题**：`Kei × Gemini`（可通过配置覆盖）。
8. **提示方式**：默认保留现有“Kei 改写 → 过渡语 → 发给 Gemini → Kei 转述回群”的流程；发给 Antigravity 的内容必须包含老师的原始任务，避免改写丢信息。第一版按“纯问答”处理，提示词里要求 Gemini 不要调用工具、不要修改文件；以后要允许它执行任务另做设计。
9. **消息身份**：接受外部 `send-message` 的 SYSTEM/agent 身份。若 POC 发现系统消息不能触发回复，这就是阻塞项，先停下告知用户；不要自行绕过 sidecar 限制。
10. **角色设定**：最小改动——保留“Claude 参与创造 Kei”的历史身世和现有用户记忆，只把“Kei 当前可以联系、只能通过指令联系”的对象从 Claude 改成 Gemini；更新 persona 中的联络说明、过渡语、seed。**不要批量删除已有长期记忆。**
11. **旧 Claude 命令**：不保留别名；从代码、guard、帮助、测试、文档中移除。
12. **App 生命周期**：命令只在 Antigravity 正在运行且已登录时可用；不可用时给清晰提示，不自动启动 App、不自动创建新会话。若之后要自动启动，另行确认。
13. **并发与超时**：全局会话只能串行处理，用 `asyncio.Semaphore(1)`；设置合理且可配置的超时；超时或失败不能偷偷新建另一条会话。若会话被删除/无效，报告并需要重建（建议增加 `@Kei Gemini reset` 作为显式重建入口）。
14. **安全**：不记录 CSRF token；不把 token 拼进日志/消息；消息文本通过参数数组传给子进程，避免 shell 注入。

## 6. 先做 POC（阻塞项）

在正式修改指令前，先创建一条独立的测试会话验证。注意：会消耗 Antigravity 额度并在用户的 App 中留下真实对话；测试前确认用户同意。**不要操作当前运行着本任务的会话本身**。

1. 找到运行中最新的 hub，设置 `ANTIGRAVITY_LS_ADDRESS=http://127.0.0.1:<httpPort>` 和 `ANTIGRAVITY_CSRF_TOKEN`。
2. 设置 `ANTIGRAVITY_PROJECT_ID=outside-of-project`，调用 `agentapi new-conversation --title="Kei × Gemini POC" ...`，用一个简单、明确不调用工具的提问（例如让它只回复“收到”）。
3. 记录新会话 ID；检查：
   - Antigravity 桌面侧栏里能看到它；
   - `get-conversation-metadata` 能查到；
   - App 的 `conversation_summaries.db` 中出现该 ID；
   - 对应 `brain/<id>/.system_generated/logs/transcript*.jsonl` 存在。
4. 用普通 `send-message <id> <content>` 发送第二条消息，确认：
   - Gemini 在同一个会话里回复（没有新会话）；
   - SYSTEM/agent 身份在 UI 中如何显示，是否可接受；
   - transcript 中出现新的最终回答，能确定“轮次结束”的判定方式；
   - 回复不会触发工具/权限等待。
5. 重启 Antigravity，重新发现端口/token，用同一个 ID 再发一条，确认会话可复用。
6. 测试关闭 App、使用无效/已删除会话、CSRF/端口变化时的报错路径。
7. 把 POC 结果和最终 conversation id/选择的 project/model 写回本文档或单独记录，然后才开始改生产代码。

**停止条件**：如果第 4 步无法触发 Gemini 回复、或读不到可靠最终回答、或会话不能在桌面 App 中浏览，停止实施并报告用户；不要改用 CLI/API 偷偷绕过。

## 7. 生产代码改动清单

### 7.1 新增 Antigravity 客户端

建议新增独立模块（名称自定，例如 `bot/plugins/agent/antigravity_gemini.py`），职责：

- 发现活动语言服务器：
  - 读取 hub 文件，校验 PID/端口有效性；使用 `httpPort`；
  - 构造环境变量，调用 `language_server.exe agentapi`；找不到/未运行时返回可读错误。
- 会话管理：
  - 读取/保存 `data/kei_gemini/session.json`；
  - 用 `get-conversation-metadata` 校验已存 ID；
  - 首次调用创建会话并写入 ID；后续只使用该 ID；
  - `reset` 显式清空/重建（建议）。
- 消息发送与等待：
  - 发送前记录基线步骤号/时间，避免把旧回复当作新回复；
  - 用普通 `send-message` 继续会话；
  - 轮询 transcript（辅以 summaries 的 IDLE 状态或等价信号）直到本轮完成，取最终模型回答；
  - 不依赖 `send-message` 的返回码判断会话存在。
- 并发/超时/错误：
  - Semaphore(1) 串行；
  - 不自动创建第二条会话；
  - 错误信息统一以 Gemini/Antigravity 为主题，对群友可读。
- 日志：
  - 记录 conversation id 和步骤信息即可；绝不记录 CSRF token。

### 7.2 修改现有 Agent 插件

- 替换 `_TRANSITIONS` 中所有 Claude 文案为 Gemini 文案（可选保留日语混用风格）。
- 去掉 `_CLAUDE_PREAMBLE`、`_CLAUDE_PATH` / npm 回退路径、`_call_claude()`、Claude session/log helper。
- 替换 `claude_cmd` / `handle_claude_cmd` 为 Gemini 指令；保留与 `remind` / `daily` 的共用逻辑不变。
- `_seed_kei_claude_memory()`：改为 Gemini 关系 seed 或更新现有 seed 逻辑；注意现有 1.0 锁定记忆会与新联络方式冲突，见 §5.10 与 §9。
- 保留 `to_me`、Sensei 权限、KEI ON、LLM 可用性检查。
- 统一回复长度上限（原 2000 字符）和最终错误文案。

### 7.3 角色设定与记忆

- [bot/plugins/llm_chat/persona.py](bot/plugins/llm_chat/persona.py) 中“可以和 Claude 对话 / 只能在 @Kei Claude 时联系 Claude”的段落改为 Gemini。
- 保留 Claude 作为过去创造者/前辈的设定（默认）；如果用户之后要求彻底清除，另做 persona/记忆迁移。
- **已有记忆问题**：旧 seed 会写入一条 imp=1.0 的锁定记忆：“……Claude 是我的搭档……复杂的事情我会请教他。”只改 persona 不会改这条记忆。实施时需要制定明确的更新方式（更新特定 seed 记忆 / 添加 Gemini 说明 / 与用户确认），不能批量清空用户记忆。
- 过渡语、日志标签（`[Claude回复]` → `[Gemini回复]`）、相关提示词同步修改。

### 7.4 指令边界、帮助、测试

- `COMMAND_PREFIXES`：移除 `Claude`，加入 `gemini`。
- [tests/test_command_bypass.py](tests/test_command_bypass.py)：将 Claude 参数换成 Gemini，保留全部守卫测试。
- [tests/test_help_lists.py](tests/test_help_lists.py)：`SENSEI_ONLY` 中 `Claude` → `Gemini`；确认隐藏帮助清单同步。
- 新增测试：
  - hub/端口/环境变量发现逻辑（含 stale hub、App 未运行）；
  - `new-conversation` / `send-message` 参数构造、会话持久化、reset；
  - 最终回答解析/轮询（用固定 transcript 样本，不依赖真实 App）；
  - 指令解析大小写、权限、KEI ON 门控；
  - 超时、无效 conversation id、并发请求。
  - 如可行，用 tests 标记跳过真实 App 集成，只做手动 POC。
- 更新 [README.md](README.md)、[CLAUDE.md](CLAUDE.md)、[DEEPSEEK.md](DEEPSEEK.md)。
- 按项目惯例 bump patch 版本；更新 CLAUDE.md 当前版本/测试数。

## 8. 验收标准

- [ ] `@Kei Claude <任务>` 不再作为指令处理；`@Kei Gemini <任务>`（大小写均可）在 Sensei 且 KEI ON 的群生效。
- [ ] 第一次调用会新建一条 Antigravity 会话，带固定标题，能在桌面 App 中打开浏览。
- [ ] 第二次及以后调用都写入同一个 conversation ID，Antigravity 中不会出现多条 Kei/Gemini 会话。
- [ ] 机器人重启、Antigravity 重启后仍能复用该会话；端口/CSRF 变化能自动重新发现。
- [ ] Kei 在 QQ 群给老师返回 Gemini 回复的转述/摘要；完整内容可在 Antigravity 里查看。
- [ ] 会话被删除、App 未开、超时等情况有清晰提示，且不会自动新建第二条会话。
- [ ] 不影响 `@Kei` 普通聊天、DeepSeek 主模型、`remind` / `daily` 和其他插件。
- [ ] 现有测试全部通过；新增测试覆盖核心逻辑；CLAUDE.md、DEEPSEEK.md、README 同步更新。
- [ ] 旧 `data/kei_claude/` 未被删除，未修改用户其他记忆。

## 9. 风险、已知限制与明确不做

- **内部接口风险**：`agentapi`、hub、CSRF、transcript、summaries DB 都是桌面 App 的内部/半公开机制；App 更新可能改参数、文件结构或限制。失败时给清晰错误，不要静默降级。
- **消息身份**：外部调用不能用 `--as-user`；后续消息会显示为 SYSTEM/agent 消息。若用户坚持“所有消息都必须是用户消息”，需要做 Antigravity sidecar 桥接（官方允许 sidecar 使用 `--as-user` 并监听 Stop 等事件），这是更大、更侵入的方案，需单独批准。
- **工具/权限**：Antigravity 是 agentic 环境。默认应使用 `outside-of-project` 或专用空项目，并在提示中禁止工具/文件修改；POC 要确认不会因工具审批卡住。
- **读取回答的稳定性**：目前没有官方 agentapi “取消息”命令，需要依赖 transcript / summaries 文件；必须基于基线步骤读取本轮最终回答，处理多条步骤和错误。
- **单会话全局化**：所有群共用一条会话，并发需串行；不同用户（只有 Sensei 能用）共享上下文和额度。
- **不迁移旧会话**：旧 `data/kei_claude/chat.md` 保留但不再用于新指令；不与 Antigravity 中的新会话合并。
- **不做的备选**：官方 `agy` CLI（不在桌面 App 中展示）、直接 Gemini API（不在 Antigravity 中留对话）、伪造 sidecar / 绕过 `--as-user` 限制。
- **不做的范围**：第二批三项、与本次无关的重构、删除历史数据、完整重写 Kei 身世（除非用户另行要求）。

## 10. 测试环境备注

本仓库当前测试基线为 `374 passed, 2 skipped`。本次核对所在工具会话里 `HTTP_PROXY/HTTPS_PROXY/NO_PROXY` 被注入，其中 `NO_PROXY` 的 IPv6 项会让 `httpx 0.28.1` 在构造客户端时抛 `InvalidURL`，导致所有使用 `httpx_mock` 的测试出现 “mocked but not requested”；在该会话里需要清掉这几个环境变量后运行测试。正常终端如无此现象可忽略。

## 11. 参考链接

- [Sidecars | Antigravity Docs](https://antigravity.google/docs/sidecars/)（agentapi、projectId、sidecar）
- [Headless mode | Antigravity CLI](https://antigravity.google/docs/cli/headless/)（CLI 的 headless 与会话 ID，仅供对照）
- [Why don't IDE/Desktop and CLI/Web share sessions](https://discuss.ai.google.dev/t/why-dont-ide-desktop-and-cli-web-share-sessions/201201/2)（桌面 App 与 CLI 会话分开）
- 项目内：[bot/plugins/agent/__init__.py](bot/plugins/agent/__init__.py)、[bot/plugins/llm_chat/persona.py](bot/plugins/llm_chat/persona.py)、[tests/test_help_lists.py](tests/test_help_lists.py)、[tests/test_command_bypass.py](tests/test_command_bypass.py)
