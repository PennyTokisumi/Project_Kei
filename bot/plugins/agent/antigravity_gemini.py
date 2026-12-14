"""Antigravity 桌面端 Gemini 会话客户端（供 @Kei Gemini 指令使用）

连接运行中的 Antigravity 桌面 App 语言服务器：
- 发现活跃 hub：扫描 ``%USERPROFILE%/.gemini/antigravity/daemon/hub_*.json``，
  核验 PID 存活且映像名为 ``language_server``，取 ``httpPort`` 与 CSRF token；
- 校验会话与状态：走官方 Connect HTTP+JSON ``ConversationService/GetConversation``
  （经 ``utils.http.new_client`` 且 ``trust_env=False`` 直连本机，绕开系统代理）；
- 建会话与续聊：调用 ``language_server.exe agentapi new-conversation / send-message``
  （参数数组，不用 shell；清理继承的 ``ANTIGRAVITY_*`` 环境变量）；
- 读取回答：按发送前记录的 ``step_index`` 基线轮询 ``transcript.jsonl``，
  直到 ``runState == RUN_STATE_IDLE`` 并取最后一条最终 ``PLANNER_RESPONSE``。

安全约束：绝不将 CSRF token 写入日志、异常消息或群消息。
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from nonebot import logger as nb_logger

from config import DATA_DIR, config
from utils.http import new_client

_TZ_CST = timezone(timedelta(hours=8))

_KEI_GEMINI_DIR = DATA_DIR / "kei_gemini"
_SESSION_FILE = _KEI_GEMINI_DIR / "session.json"
_CHAT_LOG = _KEI_GEMINI_DIR / "chat.md"

_POLL_INTERVAL_SECONDS = 1.0
_IDLE_FLUSH_GRACE_SECONDS = 3.0
_AGENTAPI_CMD_TIMEOUT = 30.0
_MAX_RESULT_CHARS = 4000

_gemini_semaphore = asyncio.Semaphore(1)


class GeminiError(RuntimeError):
    """面向群内可读的 Antigravity / Gemini 调用错误"""


@dataclass(frozen=True)
class HubInfo:
    """活跃 Antigravity 语言服务器连接信息"""

    pid: int
    http_port: int
    csrf_token: str
    ls_version: str = ""
    file_name: str = ""

    def __repr__(self) -> str:
        # 绝不在日志/traceback 中暴露 csrf_token
        return (
            f"HubInfo(pid={self.pid}, http_port={self.http_port}, "
            f"ls_version={self.ls_version!r}, file_name={self.file_name!r}, "
            f"csrf_token='***')"
        )


@dataclass(frozen=True)
class GeminiReply:
    """一次 @Kei Gemini 轮次的结果"""

    conversation_id: str
    text: str
    model: str = ""
    created_new: bool = False


# ─── 路径定位 ──────────────────────────────────────────────────


def antigravity_dir() -> Path:
    """Antigravity 用户数据目录（%USERPROFILE%/.gemini/antigravity）"""
    home = Path(os.environ.get("USERPROFILE") or str(Path.home()))
    return home / ".gemini" / "antigravity"


def daemon_dir() -> Path:
    return antigravity_dir() / "daemon"


def projects_config_dir() -> Path:
    """Antigravity 已注册项目配置目录（%USERPROFILE%/.gemini/config/projects）"""
    home = Path(os.environ.get("USERPROFILE") or str(Path.home()))
    return home / ".gemini" / "config" / "projects"


def _normalize_fs_path(path_or_uri: str) -> str:
    """把本地路径或 file:/// URI 归一化为小写绝对路径字符串（跨大小写/斜杠比对）"""
    raw = (path_or_uri or "").strip()
    if not raw:
        return ""
    if raw.lower().startswith("file://"):
        parsed = urllib.parse.urlparse(raw)
        path_part = urllib.parse.unquote(parsed.path)
        # Windows file:///h%3A/Agent/... -> /h:/Agent/... -> h:/Agent/...
        if len(path_part) >= 3 and path_part[0] == "/" and path_part[2] == ":":
            path_part = path_part[1:]
        raw = path_part
    return os.path.normcase(os.path.normpath(raw))


def resolve_project_id(
    configured_project_id: str,
    sandbox_dir: str = "",
    *,
    projects_dir: Optional[Path] = None,
) -> str:
    """解析创建 Antigravity 会话时要用的 projectId

    规则：
    1. 若显式配置了具体 projectId（非空、非 ``auto``、非 ``outside-of-project``），直接使用；
    2. 否则按 ``sandbox_dir`` 在 Antigravity 的 ``projects/*.json`` 中只读匹配对应 Project；
    3. 还没在 Antigravity UI 中注册为 Project 时，回退 ``outside-of-project``。
    """
    explicit = (configured_project_id or "").strip()
    if explicit and explicit.lower() not in ("auto", "outside-of-project"):
        return explicit

    target_norm = _normalize_fs_path(sandbox_dir)
    if target_norm:
        root = projects_dir if projects_dir is not None else projects_config_dir()
        if root.exists():
            for path in sorted(root.glob("*.json")):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if not isinstance(data, dict):
                    continue
                pid = (data.get("id") or "").strip()
                if not pid:
                    continue
                resources = (data.get("projectResources") or {}).get("resources") or []
                for res in resources:
                    if not isinstance(res, dict):
                        continue
                    uri = res.get("folderUri") or (res.get("gitFolder") or {}).get("folderUri") or ""
                    if uri and _normalize_fs_path(uri) == target_norm:
                        return pid

    return explicit or "outside-of-project"


def transcript_path(conversation_id: str) -> Path:
    return (
        antigravity_dir()
        / "brain"
        / conversation_id
        / ".system_generated"
        / "logs"
        / "transcript.jsonl"
    )


def language_server_exe() -> Optional[Path]:
    """定位 Antigravity 桌面端内置的 language_server.exe"""
    local_app = os.environ.get("LOCALAPPDATA")
    candidates: list[Path] = []
    if local_app:
        candidates.append(
            Path(local_app)
            / "Programs"
            / "antigravity"
            / "resources"
            / "bin"
            / "language_server.exe"
        )
    candidates.append(
        Path.home()
        / "AppData"
        / "Local"
        / "Programs"
        / "antigravity"
        / "resources"
        / "bin"
        / "language_server.exe"
    )
    for path in candidates:
        if path.exists():
            return path
    return None


# ─── 活跃 Hub 发现 ─────────────────────────────────────────────


def _is_language_server_image(image_path: str) -> bool:
    name = os.path.basename(image_path or "").lower()
    return "language_server" in name


def _pid_is_language_server(pid: int) -> bool:
    """校验 PID 是否存活且确实为 Antigravity 的 language_server 进程"""
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_int <= 0:
        return False

    if os.name != "nt":
        try:
            os.kill(pid_int, 0)
            return True
        except OSError:
            return False

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid_int)
    if not handle:
        return False
    try:
        size = ctypes.c_ulong(32768)
        buf = ctypes.create_unicode_buffer(size.value)
        if not kernel32.QueryFullProcessImageNameW(
            handle, 0, buf, ctypes.byref(size)
        ):
            return False
        return _is_language_server_image(buf.value)
    finally:
        kernel32.CloseHandle(handle)


def discover_active_hub(
    daemon_path: Optional[Path] = None,
    *,
    pid_checker=_pid_is_language_server,
) -> Optional[HubInfo]:
    """扫描 hub_*.json，返回最新且对应进程存活的活跃语言服务器信息"""
    root = daemon_path if daemon_path is not None else daemon_dir()
    if not root.exists():
        return None

    files = sorted(
        root.glob("hub_*.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for path in files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue

        pid = data.get("pid")
        http_port = data.get("httpPort")
        csrf_token = (data.get("csrfToken") or "").strip()
        if not pid or not http_port or not csrf_token:
            continue

        try:
            pid_int = int(pid)
            port_int = int(http_port)
        except (TypeError, ValueError):
            continue
        if port_int <= 0:
            continue

        if not pid_checker(pid_int):
            continue

        return HubInfo(
            pid=pid_int,
            http_port=port_int,
            csrf_token=csrf_token,
            ls_version=str(data.get("lsVersion") or ""),
            file_name=path.name,
        )
    return None


# ─── 会话持久化（data/kei_gemini/）──────────────────────────────


def load_session(session_file: Optional[Path] = None) -> Optional[dict]:
    path = session_file or _SESSION_FILE
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict) or not data.get("conversation_id"):
        return None
    return data


def save_session(
    conversation_id: str,
    *,
    title: str = "",
    project_id: str = "",
    model: str = "",
    message_count: int = 0,
    created_at: Optional[str] = None,
    session_file: Optional[Path] = None,
) -> dict:
    path = session_file or _SESSION_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "conversation_id": conversation_id,
        "title": title or config.antigravity_title,
        "project_id": project_id or config.antigravity_project_id,
        "model": model,
        "created_at": created_at
        or datetime.now(_TZ_CST).strftime("%Y-%m-%d %H:%M:%S"),
        "message_count": message_count,
    }
    path.write_text(
        json.dumps(record, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return record


def reset_session(session_file: Optional[Path] = None) -> bool:
    """清除本地记录的会话 ID（不删除 Antigravity 里的历史对话）"""
    path = session_file or _SESSION_FILE
    if path.exists():
        path.unlink(missing_ok=True)
        return True
    return False


def append_chat_log(
    kei_msg: str,
    gemini_reply: str,
    *,
    chat_log: Optional[Path] = None,
) -> None:
    path = chat_log or _CHAT_LOG
    path.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(_TZ_CST).strftime("%Y-%m-%d %H:%M")
    entry = f"## {ts}\n**Kei:** {kei_msg}\n**Gemini:** {gemini_reply}\n\n"
    with open(path, "a", encoding="utf-8") as f:
        f.write(entry)


# ─── ConversationService HTTP+JSON ──────────────────────────────


async def get_conversation(
    hub: HubInfo,
    conversation_id: str,
) -> Optional[dict]:
    """查询会话元数据与运行状态；不存在时返回 None，连接失败抛 GeminiError"""
    url = (
        f"http://127.0.0.1:{hub.http_port}"
        "/product.v1.ConversationService/GetConversation"
    )
    headers = {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
        "x-antigravity-csrf-token": hub.csrf_token,
    }
    try:
        # trust_env=False：本机环回地址绝不走 Clash 等系统代理
        async with new_client(timeout=15.0, trust_env=False) as client:
            resp = await client.post(
                url,
                headers=headers,
                json={"conversationId": conversation_id},
            )
    except Exception as e:
        raise GeminiError(
            f"[Gemini 暂时无法连接：Antigravity 语言服务器无响应（{type(e).__name__}）]"
        ) from e

    if resp.status_code == 404:
        return None

    try:
        data = resp.json()
    except Exception:
        data = {}

    if resp.status_code != 200:
        if isinstance(data, dict) and data.get("code") == "not_found":
            return None
        raise GeminiError(
            f"[Gemini 状态查询失败：HTTP {resp.status_code}]"
        )

    return data if isinstance(data, dict) else None


# ─── agentapi 子进程调用 ────────────────────────────────────────


def build_agentapi_env(
    hub: HubInfo,
    *,
    project_id: Optional[str] = None,
    base_env: Optional[dict[str, str]] = None,
) -> dict[str, str]:
    """构造干净的外部调用环境变量（剥离继承的 ANTIGRAVITY_* 防止误绑会话）"""
    source = base_env if base_env is not None else os.environ
    env = {
        k: v for k, v in source.items()
        if not k.upper().startswith("ANTIGRAVITY_")
    }
    env["ANTIGRAVITY_LS_ADDRESS"] = f"http://127.0.0.1:{hub.http_port}"
    env["ANTIGRAVITY_CSRF_TOKEN"] = hub.csrf_token
    if project_id:
        env["ANTIGRAVITY_PROJECT_ID"] = project_id
    return env


def build_new_conversation_args(
    ls_exe: Path,
    prompt: str,
    *,
    title: str = "",
    model: str = "",
) -> list[str]:
    args = [str(ls_exe), "agentapi", "new-conversation"]
    if model.strip():
        args.append(f"--model={model.strip()}")
    if title.strip():
        args.append(f"--title={title.strip()}")
    args.append(prompt)
    return args


def build_send_message_args(
    ls_exe: Path,
    conversation_id: str,
    content: str,
) -> list[str]:
    return [str(ls_exe), "agentapi", "send-message", conversation_id, content]


async def _run_agentapi(args: list[str], env: dict[str, str]) -> dict:
    """通过参数数组执行 language_server.exe agentapi（不使用 shell）"""
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(), timeout=_AGENTAPI_CMD_TIMEOUT
        )
    except asyncio.TimeoutError as e:
        try:
            proc.kill()
        except Exception:
            pass
        raise GeminiError("[Gemini 请求发送超时，请检查 Antigravity 状态]") from e
    except FileNotFoundError as e:
        raise GeminiError(
            "[Gemini 暂时无法连接：未找到 Antigravity language_server.exe]"
        ) from e
    except Exception as e:
        raise GeminiError(f"[Gemini 调用失败：{type(e).__name__}]") from e

    out_text = stdout.decode("utf-8", errors="replace").strip()
    err_text = stderr.decode("utf-8", errors="replace").strip()

    if proc.returncode != 0:
        detail = (err_text or out_text)[:200]
        raise GeminiError(
            f"[Gemini 调用失败（exit={proc.returncode}）：{detail}]"
        )

    try:
        return json.loads(out_text) if out_text else {}
    except json.JSONDecodeError as e:
        raise GeminiError(
            f"[Gemini 返回了无法解析的响应：{out_text[:120]}]"
        ) from e


# ─── Transcript 解析（纯函数，脱网可单测）────────────────────────


def read_transcript_steps(path: Path) -> list[dict]:
    """读取 transcript.jsonl，容错忽略未写完的残行"""
    if not path.exists():
        return []
    steps: list[dict] = []
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            steps.append(obj)
    return steps


def max_step_index(steps: list[dict]) -> int:
    best = -1
    for step in steps:
        idx = step.get("step_index")
        if isinstance(idx, int) and idx > best:
            best = idx
    return best


def extract_turn_result(steps: list[dict], baseline_step: int) -> dict:
    """从 baseline_step 之后的新步骤中提取本轮最终回答 / 错误 / 待审批工具

    实测规律（POC 验证）：
    - 工具调用轮：``PLANNER_RESPONSE`` 带 ``tool_calls``，``content`` 为空；
    - 工具输出：``type == "GENERIC"``（不是 ``PLANNER_RESPONSE``）；
    - 最终回答：``source == "MODEL"``、``type == "PLANNER_RESPONSE"``、
      ``status == "DONE"``、无 ``tool_calls`` 且 ``content`` 非空。
    """
    new_steps = [
        s for s in steps
        if isinstance(s.get("step_index"), int) and s["step_index"] > baseline_step
    ]
    new_steps.sort(key=lambda s: s["step_index"])

    final_text = ""
    fallback_text = ""
    error_text = ""
    model = ""

    for step in new_steps:
        if step.get("model"):
            model = str(step["model"])
        stype = step.get("type")
        source = step.get("source")
        status = step.get("status")
        content = (step.get("content") or "").strip()
        tool_calls = step.get("tool_calls") or []

        if stype == "ERROR_MESSAGE" or status == "ERROR":
            if content:
                error_text = content
        elif source == "MODEL" and stype == "PLANNER_RESPONSE" and status == "DONE":
            if content and not tool_calls:
                final_text = content
            elif content:
                fallback_text = content

    pending_tools: list[str] = []
    if new_steps:
        last_step = new_steps[-1]
        if last_step.get("type") == "PLANNER_RESPONSE" and last_step.get("tool_calls"):
            for tc in last_step.get("tool_calls") or []:
                if isinstance(tc, dict) and tc.get("name"):
                    pending_tools.append(str(tc["name"]))

    return {
        "final_text": final_text or fallback_text,
        "error_text": error_text,
        "pending_tools": pending_tools,
        "model": model,
        "new_step_count": len(new_steps),
    }


# ─── 主编排入口 ────────────────────────────────────────────────


async def ask_gemini(
    prompt: str,
    *,
    first_turn_preamble: str = "",
) -> GeminiReply:
    """向 Antigravity 桌面端的单一 Kei × Gemini 会话发送消息并等待本轮回复"""
    async with _gemini_semaphore:
        ls_exe = language_server_exe()
        if ls_exe is None:
            raise GeminiError(
                "[Gemini 暂时无法连接：未找到 Antigravity 桌面端程序]"
            )

        hub = discover_active_hub()
        if hub is None:
            raise GeminiError(
                "[Gemini 暂时无法连接：Antigravity 桌面端未运行，请先打开 Antigravity]"
            )

        title = config.antigravity_title
        project_id = resolve_project_id(
            config.antigravity_project_id,
            config.antigravity_sandbox_dir,
        )
        model = config.antigravity_model
        timeout_sec = max(15, int(config.antigravity_timeout))

        session = load_session()
        created_new = False

        if session is not None:
            cid = str(session["conversation_id"])
            conv = await get_conversation(hub, cid)
            if conv is None:
                raise GeminiError(
                    "[Gemini 现有会话已不存在或已被删除（未自动新建会话）。"
                    "请发送 @Kei Gemini reset 后重新发起对话]"
                )

            run_state = (conv.get("state") or {}).get("runState")
            if run_state == "RUN_STATE_RUNNING":
                raise GeminiError(
                    f"[Gemini 上一轮任务仍在运行或等待桌面端批准，请先在 Antigravity "
                    f"中查看会话「{session.get('title') or title}」]"
                )

            tpath = transcript_path(cid)
            baseline_step = max_step_index(read_transcript_steps(tpath))

            env = build_agentapi_env(hub)
            args = build_send_message_args(ls_exe, cid, prompt)
            await _run_agentapi(args, env)
            nb_logger.info(
                f"[Agent] 已向 Antigravity 会话 {cid} 发送续聊消息 (baseline={baseline_step})"
            )
        else:
            first_prompt = (
                f"{first_turn_preamble.strip()}\n\n{prompt}"
                if first_turn_preamble.strip()
                else prompt
            )
            env = build_agentapi_env(hub, project_id=project_id)
            args = build_new_conversation_args(
                ls_exe, first_prompt, title=title, model=model
            )
            resp = await _run_agentapi(args, env)
            cid = (
                resp.get("response", {})
                .get("newConversation", {})
                .get("conversationId", "")
                .strip()
            )
            if not cid:
                raise GeminiError(
                    "[Gemini 创建会话失败：Antigravity 未返回 conversationId]"
                )
            created_new = True
            baseline_step = -1
            tpath = transcript_path(cid)
            session = save_session(
                cid,
                title=title,
                project_id=project_id,
                model=model,
                message_count=0,
            )
            nb_logger.info(
                f"[Agent] 已创建 Antigravity 会话 {cid} "
                f"(title={title!r}, project={project_id!r}, model={model or 'default'!r})"
            )

        # 轮询直到 RUN_STATE_IDLE 且拿到最终回答
        deadline = time.monotonic() + timeout_sec
        idle_since: Optional[float] = None
        last_result: dict = {
            "final_text": "",
            "error_text": "",
            "pending_tools": [],
            "model": "",
            "new_step_count": 0,
        }

        while time.monotonic() < deadline:
            conv = await get_conversation(hub, cid)
            if conv is None:
                raise GeminiError(
                    "[Gemini 会话在执行过程中被删除，请稍后发送 @Kei Gemini reset 重建]"
                )

            run_state = (conv.get("state") or {}).get("runState")
            steps = read_transcript_steps(tpath)
            last_result = extract_turn_result(steps, baseline_step)

            if run_state == "RUN_STATE_IDLE":
                if last_result["final_text"]:
                    reply_text = last_result["final_text"]
                    if len(reply_text) > _MAX_RESULT_CHARS:
                        reply_text = (
                            reply_text[:_MAX_RESULT_CHARS]
                            + f"\n\n[Gemini 回复 — 已截断至前 {_MAX_RESULT_CHARS} 字符，"
                            f"完整内容请在 Antigravity 查看]"
                        )
                    save_session(
                        cid,
                        title=session.get("title") or title,
                        project_id=session.get("project_id") or project_id,
                        model=last_result["model"] or session.get("model") or model,
                        message_count=int(session.get("message_count", 0)) + 1,
                        created_at=session.get("created_at"),
                    )
                    append_chat_log(prompt, reply_text)
                    return GeminiReply(
                        conversation_id=cid,
                        text=reply_text,
                        model=last_result["model"] or model,
                        created_new=created_new,
                    )
                if last_result["error_text"]:
                    raise GeminiError(
                        f"[Gemini 处理出错：{last_result['error_text'][:300]}]"
                    )
                # 刚变成 IDLE 时给 transcript 落盘留一点宽限
                if idle_since is None:
                    idle_since = time.monotonic()
                elif time.monotonic() - idle_since >= _IDLE_FLUSH_GRACE_SECONDS:
                    raise GeminiError(
                        "[Gemini 本轮已结束，但未产出可读取的文本回复，请到 Antigravity 桌面端查看]"
                    )
            else:
                idle_since = None

            await asyncio.sleep(_POLL_INTERVAL_SECONDS)

        shown_title = session.get("title") or title
        if last_result["pending_tools"]:
            tools_str = "、".join(last_result["pending_tools"])
            raise GeminiError(
                f"[Gemini 等待超时（{timeout_sec}s）：正在等待 Antigravity 桌面端批准或完成工具"
                f"（{tools_str}），请到桌面端查看会话「{shown_title}」]"
            )
        raise GeminiError(
            f"[Gemini 处理超时（{timeout_sec}s），完整进度请在 Antigravity 桌面端查看会话「{shown_title}」]"
        )
