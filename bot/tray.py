"""系统托盘图标 - 显示机器人运行状态，右键菜单管理"""

import logging
import os
import signal
import subprocess
import threading
from pathlib import Path

from PIL import Image, ImageDraw

try:
    import pystray
except ImportError:
    pystray = None

try:
    from nonebot import logger
except ImportError:
    logger = logging.getLogger("tray")

# ─── Windows 开机自启动 ────────────────────────────────────────
STARTUP_NAME = "Project_Kei.lnk"


def _get_startup_dir() -> Path:
    """获取 Windows 启动文件夹路径"""
    return Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / \
        "Start Menu" / "Programs" / "Startup"


def _get_shortcut_target() -> Path:
    """获取项目 start.bat 的绝对路径"""
    # tray.py 在 bot/ 下，项目根目录在上级
    return Path(__file__).resolve().parent.parent / "start.bat"


def is_autostart_enabled() -> bool:
    """检查是否已设置开机自启"""
    shortcut = _get_startup_dir() / STARTUP_NAME
    return shortcut.exists()


def set_autostart(enable: bool):
    """设置或取消 Windows 开机自启

    在启动文件夹创建/删除 start.bat 的快捷方式。
    """
    shortcut = _get_startup_dir() / STARTUP_NAME

    if enable:
        _create_shortcut(shortcut, _get_shortcut_target())
        logger.info(f"已设置开机自启: {shortcut}")
    else:
        if shortcut.exists():
            shortcut.unlink()
            logger.info(f"已取消开机自启: {shortcut}")


def _create_shortcut(shortcut_path: Path, target: Path):
    """通过 VBScript 创建 Windows .lnk 快捷方式"""
    vbs = f'''
Set WshShell = WScript.CreateObject("WScript.Shell")
Set link = WshShell.CreateShortcut("{shortcut_path}")
link.TargetPath = "{target}"
link.WorkingDirectory = "{target.parent}"
link.WindowStyle = 7
link.Description = "Project_Kei 启动"
link.Save
'''
    # 写入临时 vbs 并执行
    vbs_path = shortcut_path.with_suffix(".vbs.tmp")
    vbs_path.write_text(vbs, encoding="gbk")
    os.system(f'cscript //nologo "{vbs_path}"')
    vbs_path.unlink(missing_ok=True)


# ─── 状态信息 ──────────────────────────────────────────────────

_status = {
    "targets_total": 0,
    "alive": True,
    "ready": False,
}
_lock = threading.Lock()


def update_status(*, targets_total: int = None, alive: bool = None):
    """更新托盘状态信息（线程安全）"""
    with _lock:
        if targets_total is not None:
            _status["targets_total"] = targets_total
        if alive is not None:
            _status["alive"] = alive


def set_ready():
    """标记启动完成，供 TrayIcon.set_ready 调用"""
    with _lock:
        _status["ready"] = True


def _get_tooltip() -> str:
    """生成悬停提示文字"""
    with _lock:
        total = _status["targets_total"]
        alive = _status["alive"]
        ready = _status["ready"]
    if not ready:
        return "Project_Kei | 启动中..."
    if alive:
        if total == 0:
            return "Project_Kei | 运行中 | 暂无监测目标"
        return f"Project_Kei | 运行中 | 监测: {total}个目标"
    else:
        return "Project_Kei | 异常 | 请检查日志"


# 托盘图标文件：项目根目录下的 kei_bot_icon.ico
# tray.py 在 bot/ 下，项目根目录在上级
ICON_PATH = Path(__file__).resolve().parent.parent / "kei_bot_icon.ico"

# 图标文件加载结果缓存（None = 加载失败，回退到绘制的圆点）
_icon_cache: "Image.Image | None" = None
_icon_loaded = False


def _load_icon_file() -> "Image.Image | None":
    """读取项目根目录的 kei_bot_icon.ico（只读一次并缓存）

    ICO 内可能含多个尺寸，取像素最多的那一帧交给 pystray 缩放。
    文件不存在或损坏时返回 None，由调用方回退到绘制的圆点。
    """
    global _icon_cache, _icon_loaded
    if _icon_loaded:
        return _icon_cache
    _icon_loaded = True

    try:
        with Image.open(ICON_PATH) as img:
            sizes = img.info.get("sizes") or {img.size}
            img.size = max(sizes, key=lambda s: s[0] * s[1])
            img.load()
            # convert 会生成脱离文件句柄的副本，with 退出后仍可用
            _icon_cache = img.convert("RGBA")
        logger.info(
            f"托盘图标: 已加载 {ICON_PATH.name} "
            f"({_icon_cache.width}x{_icon_cache.height})"
        )
    except Exception as e:
        logger.warning(f"托盘图标加载失败，回退到默认圆点 ({ICON_PATH}): {e}")
        _icon_cache = None

    return _icon_cache


def _create_icon(healthy: bool = True) -> Image.Image:
    """生成托盘图标

    优先使用项目根目录的 kei_bot_icon.ico；
    图标文件缺失或损坏时，回退到 Pillow 绘制的圆点（绿点 = 正常，黄点 = 启动中）。
    """
    icon = _load_icon_file()
    if icon is not None:
        return icon

    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # 绿点 或 黄点（警告色）
    color = (76, 175, 80, 255) if healthy else (255, 193, 7, 255)
    draw.ellipse([6, 6, size - 6, size - 6], fill=color)
    return img


# ─── 托盘图标 ──────────────────────────────────────────────────

class TrayIcon:
    """系统托盘图标管理器"""

    def __init__(self):
        self._icon: "pystray.Icon | None" = None
        self._thread: threading.Thread | None = None

    def _build_menu(self) -> "pystray.Menu":
        """动态构建右键菜单"""
        return pystray.Menu(
            pystray.MenuItem(
                "开机自启动",
                self._toggle_autostart,
                checked=lambda item: is_autostart_enabled(),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("关闭机器人", self._on_shutdown),
        )

    def start(self):
        """启动托盘图标（独立线程）"""
        if pystray is None:
            logger.warning("pystray 未安装，托盘图标不可用")
            return

        # 留一条启动记录：和 shutdown.log 成对出现，
        # 「有启动、没有对应退出记录」就说明进程是被外部强杀的
        _log_shutdown("进程启动（托盘已就绪）")

        # healthy=False 只影响图标文件缺失时的回退圆点颜色（黄点 = 启动中）
        icon_image = _create_icon(healthy=False)
        self._icon = pystray.Icon(
            "Project_Kei",
            icon_image,
            title="Project_Kei | 启动中...",
        )
        self._icon.menu = self._build_menu()

        def run():
            import time as _time
            # 每 5 秒刷新 tooltip
            def refresh():
                while True:
                    try:
                        self._icon.title = _get_tooltip()
                    except Exception:
                        break
                    _time.sleep(5)
            threading.Thread(target=refresh, daemon=True).start()
            self._icon.run()

        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()
        logger.info("托盘图标已启动")

    def stop(self):
        """停止托盘图标"""
        if self._icon:
            self._icon.visible = False
            self._icon.stop()
            # 等待 pystray 线程处理完 NIM_DELETE，否则图标残留
            if self._thread and self._thread.is_alive():
                self._thread.join(timeout=2.0)
            logger.info("托盘图标已停止")

    def set_ready(self):
        """标记启动完成，tooltip 切换为运行中"""
        set_ready()  # 更新模块级 status
        if self._icon:
            self._icon.icon = _create_icon(healthy=True)
            self._icon.title = _get_tooltip()
            logger.info("托盘图标: 就绪")

    def _toggle_autostart(self, icon: "pystray.Icon", item):
        """切换开机自启"""
        new_state = not is_autostart_enabled()
        set_autostart(new_state)
        # 刷新菜单
        icon.menu = self._build_menu()

    def _on_shutdown(self, icon: "pystray.Icon", item):
        """右键关闭机器人 — 安全关闭所有相关进程

        ⚠️ 这条路径最后走的是 `os._exit(0)`，**连 atexit 都不执行**，
        所以如果不主动写一行日志，事后完全查不到是"托盘关的"还是"崩溃/被杀"。
        2026-10-23 就因此排查了很久（表现：SnowLuma 日志干净截断、无崩溃事件、
        无关机休眠记录，整个服务凭空消失 21.5 小时）。
        """
        try:
            icon.visible = False
        except Exception:
            pass
        try:
            icon.stop()
        except Exception:
            pass
        killed = _kill_snowluma()
        _log_shutdown("托盘菜单「关闭机器人」", killed)
        # 清理 pid 文件，避免重启时误判"已在运行"
        try:
            import config
            (config.DATA_DIR / ".pid").unlink(missing_ok=True)
        except Exception:
            pass
        os._exit(0)


# ─── 进程管理 ──────────────────────────────────────────────────

def _shutdown_log_path() -> Path:
    """退出审计日志的位置：data/logs/shutdown.log"""
    try:
        import config
        return config.DATA_DIR / "logs" / "shutdown.log"
    except Exception:
        return Path("data") / "logs" / "shutdown.log"


def _log_shutdown(reason: str, killed: list[int] | None = None) -> None:
    """在进程消失前留一行痕迹

    为什么需要它：托盘关闭走的是 `os._exit(0)`，不执行 atexit、不刷日志缓冲，
    事后从任何地方都看不出"是谁关的"。这一行是唯一的证据。

    如果 `shutdown.log` 里**没有**对应时间的记录、服务却没了，
    说明是被外部强杀（taskkill / 任务管理器 / 系统会话注销），而不是点了托盘菜单。
    """
    try:
        from datetime import datetime
        path = _shutdown_log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        line = (
            f"{datetime.now():%Y-%m-%d %H:%M:%S}  {reason}  "
            f"self_pid={os.getpid()}  killed={killed or []}\n"
        )
        with open(path, "a", encoding="utf-8") as f:
            f.write(line)
            f.flush()
        logger.info(f"已记录退出原因: {line.strip()}")
    except Exception as e:
        logger.warning(f"写退出审计日志失败: {e}")


def _kill_snowluma() -> list[int]:
    """杀掉 SnowLuma 及其相关进程（cmd + node），返回被终止的 PID 列表"""
    killed = set()
    killed_order: list[int] = []

    def _kill_by_port(port):
        """通过监听端口反查 PID 并终止"""
        try:
            out = subprocess.run(
                f'netstat -ano | findstr /C:LISTENING | findstr ":{port} "',
                shell=True, capture_output=True, text=True, timeout=10,
            ).stdout
            for line in out.strip().splitlines():
                parts = line.strip().split()
                pid = parts[-1]
                if pid.isdigit() and int(pid) not in killed:
                    try:
                        os.kill(int(pid), signal.SIGTERM)
                        killed.add(int(pid))
                        killed_order.append(int(pid))
                        logger.info(f"已终止 SnowLuma 进程 PID={pid} (port {port})")
                    except Exception:
                        pass
        except Exception as e:
            logger.warning(f"端口查杀失败 (port {port}): {e}")

    def _kill_by_keyword(keyword):
        """通过命令行关键字匹配杀进程"""
        try:
            out = subprocess.run(
                f'wmic process where "commandline like \'%%{keyword}%%\'" get processid /format:csv',
                shell=True, capture_output=True, text=True, timeout=10,
            ).stdout
            for line in out.strip().splitlines():
                parts = line.split(",")
                for p in parts:
                    p = p.strip()
                    if p.isdigit() and int(p) not in killed:
                        try:
                            os.kill(int(p), signal.SIGTERM)
                            killed.add(int(p))
                            killed_order.append(int(p))
                            logger.info(f"已终止 SnowLuma 进程 PID={p} (keyword: {keyword})")
                        except Exception:
                            pass
        except Exception as e:
            logger.warning(f"关键字查杀失败 (keyword: {keyword}): {e}")

    # 1) 通过 SnowLuma 端口杀 node.exe 主体 (WebUI 5099/5100 + OneBot WS 8080)
    for port in (5099, 5100, 5101, 8080):
        _kill_by_port(port)

    # 2) 通过命令行关键字杀 cmd 父进程
    for kw in ("snowluma", "SnowLuma"):
        _kill_by_keyword(kw)

    return killed_order


# 全局单例
tray = TrayIcon()
