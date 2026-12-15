"""珞珈智学 —— 桌面应用启动器。

把现有的 Streamlit 界面装进一个原生窗口，用户不需要打开浏览器：

    双击启动 → 后台拉起本地 Streamlit 服务 → 等健康检查通过 → 弹出独立窗口
    关闭窗口 → 结束后台服务与子进程 → 退出

设计要点
--------
1. **Streamlit 跑在独立子进程**。Streamlit 内部靠 ``signal`` 与线程管理运行，
   和 GUI 主循环（Windows 消息泵）放在同一进程里容易互相干扰，也很难干净退出。
   子进程方式可以「关窗口即杀进程」，不留残余。
2. **端口自动避让**。默认从 8765 起找一个空闲端口，避免和用户自己的
   8501 开发服务撞车。
3. **服务就绪再开窗**。轮询 ``/_stcore/health``，避免窗口先出现白屏报错。
4. **源码 / 打包双模式**。PyInstaller 打包后 ``sys.executable`` 是 exe 本身，
   不能再 ``python -m streamlit``。此时改为「exe 带 ``--serve`` 参数启动自身」，
   由子进程调用 ``streamlit.web.bootstrap`` 起服务。
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

# ---------------------------------------------------------------- 运行环境
# 打包后 sys.frozen 为 True，资源随 exe 释放到 sys._MEIPASS
FROZEN = getattr(sys, "frozen", False)


def _configure_protobuf_backend() -> None:
    # The frozen Windows build hit an upb access violation when settings loaded
    # Chroma's protobuf descriptors after Streamlit. Use protobuf's supported
    # Python backend before either library is imported; keep source mode alone.
    if FROZEN and sys.platform == "win32":
        os.environ["PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION"] = "python"


_configure_protobuf_backend()

if FROZEN:
    # 打包后：app.py 等资源在 _MEIPASS 下
    APP_DIR = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    SRC_DIR = APP_DIR / "src"
else:
    APP_DIR = Path(__file__).resolve().parent
    SRC_DIR = APP_DIR / "src"

APP_SCRIPT = APP_DIR / "app.py"

if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from luojia.config import APP_NAME, APP_NAME_EN, DATA_DIR, LOG_DIR, ensure_dirs  # noqa: E402
from luojia.config import migrate_legacy_data  # noqa: E402

SERVE_FLAG = "--serve"   # 打包模式下，子进程用这个参数启动服务
#: Phase 5.2 G1.2：打包模式下启动后台任务 Worker 的参数。
#: 源码模式走 ``python -m luojia.taskruntime.worker``，打包后 exe 不能带 ``-m``，
#: 于是用「exe 自身带这个参数」进入 worker 分支。
TASK_WORKER_FLAG = "--task-worker"

WINDOW_TITLE = f"{APP_NAME} · {APP_NAME_EN}"
DEFAULT_PORT = 8765
PORT_SCAN_RANGE = 20          # 8765..8784
HEALTH_TIMEOUT = 60.0         # 等待服务就绪的总秒数
HEALTH_INTERVAL = 0.35


# ---------------------------------------------------------------- 端口
def _port_free(port: int) -> bool:
    """检测端口是否可绑定（跨平台通用做法）。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def pick_port(start: int = DEFAULT_PORT) -> int:
    for offset in range(PORT_SCAN_RANGE):
        candidate = start + offset
        if _port_free(candidate):
            return candidate
    raise RuntimeError(
        f"{start}-{start + PORT_SCAN_RANGE - 1} 端口全部被占用，请关闭其他实例后重试"
    )


# ---------------------------------------------------------------- 单实例
_LOCK_HANDLE = None   # 进程存活期间一直持有，勿关闭


def _lock_path() -> Path:
    return DATA_DIR / ".app.lock"


def acquire_instance_lock() -> bool:
    """用独占文件锁防止重复启动（同一数据目录只允许一个窗口）。

    Windows 下用 msvcrt 对文件首字节加非阻塞独占锁；进程退出时系统自动释放，
    所以即使崩溃也不会留下「锁死」的残留状态。
    """
    global _LOCK_HANDLE

    if sys.platform != "win32":  # pragma: no cover - 非 Windows 不做限制
        return True

    import msvcrt

    ensure_dirs()
    path = _lock_path()
    try:
        # 用二进制读写打开，并在加锁前确保文件至少有 1 字节
        fh = open(path, "a+b")
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write(b"0")
            fh.flush()
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    except (OSError, ValueError):
        try:
            fh.close()  # type: ignore[possibly-undefined]
        except Exception:
            pass
        return False

    _LOCK_HANDLE = fh
    return True


# ---------------------------------------------------------------- 后端服务
class StreamlitServer:
    """Streamlit 子进程的生命周期管理。"""

    def __init__(self, port: int, headless: bool = True, *, isolated_launch=None) -> None:
        self.port = port
        self.headless = headless
        self.proc: subprocess.Popen | None = None
        self._log_file = None
        self._isolated_launch = isolated_launch
        self.last_shutdown_report = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        if self._isolated_launch is not None:
            if FROZEN:
                raise RuntimeError('Isolated source-mode launch is not an EXE deployment path')
            cmd, env, log_path = self._isolated_launch.prepare(self.port)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            self._log_file = open(log_path, 'a', encoding='utf-8', buffering=1)
            self.proc = subprocess.Popen(cmd, cwd=str(APP_DIR), stdout=self._log_file,
                stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env,
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0)
            return
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        log_path = LOG_DIR / "desktop-server.log"
        self._log_file = open(log_path, "a", encoding="utf-8", buffering=1)

        # 关掉 Streamlit 自己的「首次运行」邮箱提示
        env = os.environ.copy()
        env["STREAMLIT_BROWSER_GATHER_USAGE_STATS"] = "false"
        env.setdefault("PYTHONIOENCODING", "utf-8")
        # 供界面区分「桌面窗口」与「浏览器访问」
        env["LUOJIA_DESKTOP"] = "1"

        creationflags = 0
        if sys.platform == "win32":
            # 不弹出黑色控制台窗口
            creationflags = subprocess.CREATE_NO_WINDOW

        if FROZEN:
            # 打包模式：直接执行 exe 自身，用 --serve 进入服务分支
            cmd = [sys.executable, SERVE_FLAG, str(self.port)]
        else:
            # 源码模式：标准 streamlit 命令
            cmd = [
                sys.executable,
                "-m",
                "streamlit",
                "run",
                str(APP_SCRIPT),
                "--server.port", str(self.port),
                "--server.address", "127.0.0.1",
                "--server.headless", "true" if self.headless else "false",
                "--browser.gatherUsageStats", "false",
                # 桌面场景不需要自动弹浏览器
                "--server.runOnSave", "false",
                "--client.toolbarMode", "minimal",
            ]

        self.proc = subprocess.Popen(
            cmd,
            cwd=str(APP_DIR),
            stdout=self._log_file,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=env,
            creationflags=creationflags,
        )

    def wait_until_healthy(self, timeout: float = HEALTH_TIMEOUT) -> bool:
        deadline = time.monotonic() + timeout
        url = f"{self.url}/_stcore/health"
        while time.monotonic() < deadline:
            if self.proc is not None and self.proc.poll() is not None:
                return False  # 进程已退出，无需继续等
            try:
                with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url, timeout=1.5) as resp:
                    body = resp.read().decode("utf-8", "ignore").strip().lower()
                    if resp.status == 200 and "ok" in body:
                        return True
            except (urllib.error.URLError, OSError, TimeoutError):
                pass
            time.sleep(HEALTH_INTERVAL)
        return False

    def stop(self):
        if self.proc is None and self.last_shutdown_report is not None:
            return dict(self.last_shutdown_report)
        proc, self.proc = self.proc, None
        report = {'cooperative_requested': False, 'resource_close_confirmed': False,
                  'terminated': False, 'killed': False, 'exit_code': None}
        organization_jobs=[]
        if proc is not None and proc.poll() is None and self._isolated_launch is None:
            try:
                from luojia.desktop_jobs import cancel_owned
                organization_jobs=cancel_owned(DATA_DIR,proc.pid)
                report['organization_queues_stopped']=len(organization_jobs)
                if organization_jobs:time.sleep(.3)
            except Exception as exc:report['organization_stop_error']=type(exc).__name__
        if proc is not None and self._isolated_launch is not None and proc.poll() is None:
            try:
                self._isolated_launch.channel.request(proc.pid)
                report['cooperative_requested'] = True
                proc.wait(timeout=self._isolated_launch.close_timeout)
            except Exception as exc:
                report['cooperative_error'] = type(exc).__name__
        if proc is not None and proc.poll() is None:
            report['terminated'] = True
            proc.terminate()
            try:
                proc.wait(timeout=6)
            except subprocess.TimeoutExpired:
                report['killed'] = True
                proc.kill()
                try:
                    proc.wait(timeout=4)
                except subprocess.TimeoutExpired:  # pragma: no cover
                    pass
        if proc is not None:
            report['exit_code'] = proc.poll()
            if organization_jobs and report['exit_code'] is not None:
                try:
                    from luojia.desktop_jobs import finalize_owned
                    finalize_owned(DATA_DIR,proc.pid,organization_jobs)
                except Exception as exc:report['organization_finalize_error']=type(exc).__name__
            if self._isolated_launch is not None and not report['terminated'] and not report['killed']:
                try:
                    report['resource_close_confirmed'] = report['exit_code'] == 0 and self._isolated_launch.channel.confirmed(proc.pid)
                except Exception as exc:
                    report['confirmation_error'] = type(exc).__name__
        if self._log_file is not None:
            try:
                self._log_file.close()
            except Exception:  # pragma: no cover
                pass
            self._log_file = None
        self.last_shutdown_report = report
        return dict(report)

    def last_log(self, lines: int = 20) -> str:
        path = (self._isolated_launch.scope.root / 'data/logs/desktop-server.log' if self._isolated_launch is not None
                else LOG_DIR / "desktop-server.log")
        if not path.exists():
            return ""
        try:
            content = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            return ""
        return "\n".join(content[-lines:])


# ---------------------------------------------------------------- 错误页
_ERROR_HTML = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>启动失败</title>
<style>
  body{{margin:0;height:100vh;display:flex;align-items:center;justify-content:center;
       background:#F5EFE3;color:#322D27;
       font-family:"Microsoft YaHei","Segoe UI",sans-serif;}}
  .box{{max-width:720px;padding:36px 40px;border-radius:16px;
        background:#FBF7ED;border:1px solid #C4B8A6;}}
  h1{{margin:0 0 12px;font-size:1.32rem;color:#8F312D;}}
  p{{color:#65594C;line-height:1.8;font-size:.9rem;}}
  pre{{background:#F5EFE3;border:1px solid #C4B8A6;border-radius:10px;
       padding:14px;font-size:.76rem;color:#322D27;overflow:auto;max-height:260px;
       white-space:pre-wrap;word-break:break-all;}}
  code{{color:#322D27;}}
</style></head><body>
<div class="box">
  <h1>无法启动本地服务</h1>
  <p>{reason}</p>
  <p>日志位置：<code>{log_dir}</code></p>
  <pre>{tail}</pre>
</div></body></html>"""


def _error_html(reason: str, tail: str) -> str:
    import html

    return _ERROR_HTML.format(
        reason=html.escape(reason),
        log_dir=html.escape(str(LOG_DIR)),
        tail=html.escape(tail or "（暂无日志）"),
    )


# ---------------------------------------------------------------- 服务子进程入口
def _prepare_frozen_paths() -> None:
    """确保打包后 importlib.metadata 能找到随包附带的 dist-info。

    PyInstaller 6 的 onedir 布局把数据放在 ``_internal`` 下。不同版本的
    bootloader 对 ``sys._MEIPASS`` 的指向不完全一致，这里把几个可能的目录
    都补进搜索路径；重复项会被忽略，不会影响源码模式。
    """
    if not FROZEN:
        return

    candidates = [
        Path(getattr(sys, "_MEIPASS", "")),
        Path(sys.executable).parent / "_internal",
        Path(sys.executable).parent,
    ]
    for path in candidates:
        if not path or not path.is_dir():
            continue
        value = str(path)
        if value not in sys.path:
            sys.path.insert(0, value)


def run_streamlit_service(port: int) -> None:
    """在子进程中启动 Streamlit 服务（打包模式专用）。

    打包后无法再 ``python -m streamlit``，这里直接调用 bootstrap，
    等价于命令行 ``streamlit run app.py --server.port N``。
    """
    _prepare_frozen_paths()

    # 打包后 streamlit/config.py 不在 site-packages 里，Streamlit 会误判为
    # "development mode"，进而拒绝设置 server.port。必须在这里显式关掉。
    flag_options = {
        "server.port": port,
        "server.address": "127.0.0.1",
        "server.headless": True,
        "browser.gatherUsageStats": False,
        "server.runOnSave": False,
        "client.toolbarMode": "minimal",
        "global.developmentMode": False,
    }

    from luojia.ui.theme import native_theme_options
    flag_options.update(native_theme_options())
    from streamlit.web import bootstrap

    bootstrap.load_config_options(flag_options=flag_options)
    bootstrap.run(
        str(APP_SCRIPT),
        is_hello=False,
        args=[],
        flag_options=flag_options,
    )


# ---------------------------------------------------------------- 主流程
def main() -> int:
    # Read-only startup diagnosis: prove the frozen app's configured paths before opening a window.
    if '--diagnostic-paths' in sys.argv:
        from luojia.config import APP_VERSION, DB_PATH, UPLOAD_DIR, CHROMA_DIR
        index=sys.argv.index('--diagnostic-paths')
        if index+1>=len(sys.argv):return 1
        output=Path(sys.argv[index+1])
        output.write_text(json.dumps(dict(version=APP_VERSION,frozen=FROZEN,
            protobuf_backend=os.getenv('PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION','automatic'),
            data_dir=str(DATA_DIR),db_path=str(DB_PATH),uploads=str(UPLOAD_DIR),chroma=str(CHROMA_DIR),
            app_script=str(APP_SCRIPT)),ensure_ascii=False,indent=2),encoding='utf-8')
        return 0
    # 打包模式下，子进程带 --serve 进来，只跑服务不开窗
    if SERVE_FLAG in sys.argv:
        idx = sys.argv.index(SERVE_FLAG)
        try:
            port = int(sys.argv[idx + 1])
        except (IndexError, ValueError):
            print("用法: LuojiaStudy.exe --serve <port>", file=sys.stderr)
            return 1
        run_streamlit_service(port)
        return 0

    # Phase 5.2 G1.2：后台任务 Worker。独立进程，不建窗口、不抢实例锁
    # （应用已经开着的时候也必须能起 worker）。
    if TASK_WORKER_FLAG in sys.argv:
        ensure_dirs()
        from luojia.taskruntime.worker import main as worker_cli

        return worker_cli([])

    ensure_dirs()
    migrate_legacy_data()

    if not acquire_instance_lock():
        _show_fatal(
            f"{APP_NAME} 已经在运行中。\n\n"
            "请切换到已有的窗口，或先关闭它再重新启动。"
        )
        return 2

    import webview

    try:
        port = pick_port()
    except RuntimeError as exc:
        _show_fatal(str(exc))
        return 1

    server = StreamlitServer(port)
    server.start()

    if not server.wait_until_healthy():
        tail = server.last_log(30)
        server.stop()
        # 服务起不来时也应该让用户看到原因，而不是静默退出
        window = webview.create_window(
            WINDOW_TITLE, html=_error_html("服务在限定时间内没有就绪。", tail),
            width=820, height=560,
        )
        webview.start(icon=str(APP_DIR / "assets" / "app.ico"))
        return 1

    # WebView2 默认取消下载。启用系统另存为对话框，由用户选择文件位置。
    webview.settings["ALLOW_DOWNLOADS"] = True
    webview.create_window(
        WINDOW_TITLE,
        url=server.url,
        width=1440,
        height=920,
        min_size=(1100, 720),
        resizable=True,
        text_select=True,
        confirm_close=False,
    )

    try:
        webview.start(icon=str(APP_DIR / "assets" / "app.ico"))
    finally:
        # 无论正常关闭还是异常，都必须回收子进程
        server.stop()

    return 0


def _show_fatal(message: str) -> None:
    """GUI 尚未建立时，尽量用系统弹窗告知，不行就打印。"""
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, message, f"{APP_NAME} 启动失败", 0x10)
    except Exception:  # pragma: no cover
        print(message, file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())

