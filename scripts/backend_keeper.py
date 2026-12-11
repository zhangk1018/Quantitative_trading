#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""量化后端按需守护代理（backend keeper）。

背景（2026-12-11）：
    量化后端常驻后 phys_footprint 达 3.5GB（峰值 6GB）。改为按需启停：
      1. 机器启动/登录时只拉起本 keeper（轻量），不启动 uvicorn；
      2. 前端/任何客户端访问 8000 时，keeper 自动拉起后端（内部 8001）并转发请求；
      3. 连续 20 分钟没有请求（且无数据任务 pin）时，停止后端释放内存；
      4. 数据下载/清洗任务通过 scripts/backend_lifecycle.sh acquire/release 保活，
         清洗完成后立即释放，后端随最后一个 pin 释放而停止。

端口约定：
    8000  keeper（对外，前端 Vite 代理仍指向 8000）
    8001  uvicorn 后端（仅本机）

环境变量：
    KEEPER_PORT=8000
    BACKEND_PORT=8001
    KEEPER_IDLE_TIMEOUT_SEC=1200     # 20 分钟无请求则停后端
    KEEPER_LOOP_INTERVAL_SEC=15
    KEEPER_START_TIMEOUT_SEC=90
    KEEPER_PROXY_TIMEOUT_SEC=600
    KEEPER_PIN_TTL_SEC=28800         # pin 最长 8 小时，防任务异常退出后永久保活
    KEEPER_MAX_RSS_MB=3500           # 空闲时 footprint 超限则主动重启（0=关闭）
    KEEPER_MEM_CHECK_SEC=300
"""
import json
import logging
import os
import re
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]
LOG_DIR = BASE_DIR / "logs" / "backend"
PIN_DIR = LOG_DIR / "pins"
STOP_FLAG = LOG_DIR / "stop_requested"
PID_FILE = Path("/tmp/quant_backend.pid")

KEEPER_PORT = int(os.getenv("KEEPER_PORT", "8000"))
BACKEND_PORT = int(os.getenv("BACKEND_PORT", "8001"))
IDLE_TIMEOUT = int(os.getenv("KEEPER_IDLE_TIMEOUT_SEC", "1200"))
LOOP_INTERVAL = int(os.getenv("KEEPER_LOOP_INTERVAL_SEC", "15"))
START_TIMEOUT = int(os.getenv("KEEPER_START_TIMEOUT_SEC", "90"))
PROXY_TIMEOUT = int(os.getenv("KEEPER_PROXY_TIMEOUT_SEC", "600"))
PIN_TTL = int(os.getenv("KEEPER_PIN_TTL_SEC", str(8 * 3600)))
MAX_RSS_MB = int(os.getenv("KEEPER_MAX_RSS_MB", "3500"))
MEM_CHECK_SEC = int(os.getenv("KEEPER_MEM_CHECK_SEC", "300"))

LABEL = "com.quant.backend"
VENV_PYTHON = BASE_DIR / "venv" / "bin" / "python"
BACKEND_DIR = BASE_DIR / "backend"

LOG_DIR.mkdir(parents=True, exist_ok=True)
PIN_DIR.mkdir(parents=True, exist_ok=True)

logger = logging.getLogger("backend_keeper")
logger.setLevel(logging.INFO)
_handler = RotatingFileHandler(
    LOG_DIR / "keeper.log", maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
)
_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
logger.addHandler(_handler)
logger.addHandler(logging.StreamHandler())

_start_lock = threading.Lock()
_active_lock = threading.Lock()
_active_requests = 0
_last_request = time.time()
_last_mem_check = 0.0


def _log(msg: str, level: int = logging.INFO) -> None:
    logger.log(level, msg)


def _port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _run(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _backend_pid() -> str:
    try:
        out = _run(["lsof", "-t", f"-i:{BACKEND_PORT}", "-sTCP:LISTEN"], timeout=10)
        return out.stdout.strip().splitlines()[0] if out.stdout.strip() else ""
    except Exception:
        return ""


def _active_pins() -> list[str]:
    """返回未过期的 pin 名称，并清理过期文件。"""
    now = time.time()
    live: list[str] = []
    for pin in PIN_DIR.glob("*.pin"):
        try:
            if now - pin.stat().st_mtime > PIN_TTL:
                pin.unlink(missing_ok=True)
                _log(f"清理过期 pin: {pin.name}")
                continue
            live.append(pin.stem)
        except OSError:
            continue
    return live


def _clear_stop_flag() -> None:
    try:
        STOP_FLAG.unlink(missing_ok=True)
    except OSError:
        pass


def _request_stop() -> None:
    try:
        STOP_FLAG.touch()
    except OSError:
        pass


def start_backend() -> bool:
    """通过 launchd 拉起后端；launchd 不可用时兜底直接 spawn。"""
    if _port_open(BACKEND_PORT):
        return True
    with _start_lock:
        if _port_open(BACKEND_PORT):
            return True
        _clear_stop_flag()
        _log(f"后端未运行，正在拉起（launchd {LABEL} -> :{BACKEND_PORT}）")
        started_at = time.time()
        try:
            _run(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{LABEL}"], timeout=20)
        except Exception as e:
            _log(f"launchctl kickstart 失败: {e}", logging.WARNING)

        if not _wait_port(START_TIMEOUT):
            _log("launchd 拉起超时，尝试直接 spawn uvicorn", logging.WARNING)
            _spawn_backend()
            if not _wait_port(START_TIMEOUT):
                _log("后端启动失败（两种方式均超时）", logging.ERROR)
                return False
        _log(f"后端已就绪，耗时 {time.time() - started_at:.1f}s")
        return True


def _spawn_backend() -> None:
    if not VENV_PYTHON.exists():
        _log(f"虚拟环境不存在: {VENV_PYTHON}", logging.ERROR)
        return
    env = os.environ.copy()
    env["PYTHONPATH"] = str(BACKEND_DIR)
    log_path = LOG_DIR / "quant_backend.log"
    try:
        with open(log_path, "ab", buffering=0) as log_f:
            proc = subprocess.Popen(
                [
                    str(VENV_PYTHON), "-m", "uvicorn", "core.api.main:app",
                    "--host", "0.0.0.0", "--port", str(BACKEND_PORT),
                ],
                cwd=str(BACKEND_DIR),
                env=env,
                stdout=log_f,
                stderr=log_f,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        PID_FILE.write_text(str(proc.pid), encoding="utf-8")
        _log(f"已直接 spawn 后端 PID={proc.pid}")
    except Exception as e:
        _log(f"spawn 后端失败: {e}", logging.ERROR)


def _wait_port(timeout: int) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _port_open(BACKEND_PORT):
            return True
        time.sleep(0.5)
    return False


def stop_backend(reason: str = "") -> None:
    """停止后端并释放内存。"""
    if not _port_open(BACKEND_PORT):
        return
    _log(f"停止后端（{reason or '手动'}）")
    try:
        _run(["launchctl", "kill", "SIGTERM", f"gui/{os.getuid()}/{LABEL}"], timeout=20)
    except Exception as e:
        _log(f"launchctl kill 失败: {e}", logging.WARNING)

    deadline = time.time() + 30
    while time.time() < deadline and _port_open(BACKEND_PORT):
        time.sleep(0.5)

    if _port_open(BACKEND_PORT):
        pid = _backend_pid()
        if pid:
            _log(f"SIGTERM 超时，强制结束 PID={pid}", logging.WARNING)
            try:
                _run(["kill", "-9", pid], timeout=10)
            except Exception:
                pass
    PID_FILE.unlink(missing_ok=True)
    _log("后端已停止")


def _rss_mb() -> int:
    """读取 macOS physical footprint（MB）；失败返回 0。"""
    pid = _backend_pid()
    if not pid:
        return 0
    try:
        out = _run(["footprint", "-p", pid], timeout=15)
        m = re.search(r"^phys_footprint:\s*([\d.]+)\s*MB", out.stdout, re.MULTILINE)
        return int(float(m.group(1))) if m else 0
    except Exception:
        return 0


def _maybe_stop() -> None:
    global _last_mem_check
    pins = _active_pins()
    with _active_lock:
        active = _active_requests
    if active or pins:
        return

    if STOP_FLAG.exists():
        stop_backend("数据任务完成，释放后端")
        _clear_stop_flag()
        return

    idle = time.time() - _last_request
    if idle >= IDLE_TIMEOUT:
        stop_backend(f"空闲 {int(idle)}s")
        return

    if MAX_RSS_MB > 0 and time.time() - _last_mem_check >= MEM_CHECK_SEC:
        _last_mem_check = time.time()
        rss = _rss_mb()
        if rss > MAX_RSS_MB:
            stop_backend(f"内存 footprint {rss}MB 超过 {MAX_RSS_MB}MB")


def _monitor_loop(stop_event: threading.Event) -> None:
    while not stop_event.wait(LOOP_INTERVAL):
        try:
            _maybe_stop()
        except Exception as e:
            _log(f"监控循环异常: {e}", logging.ERROR)


HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade",
}


class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "QuantKeeper/1.0"

    def log_message(self, fmt, *args):  # 静默默认访问日志
        return

    def _read_body(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        return self.rfile.read(length) if length > 0 else b""

    def _proxy(self) -> None:
        global _active_requests, _last_request
        _last_request = time.time()
        with _active_lock:
            _active_requests += 1
        started = time.time()
        try:
            if not start_backend():
                self._send_error(503, "后端启动失败，请查看 logs/backend/keeper.log")
                return

            body = self._read_body()
            headers = {}
            for key, value in self.headers.items():
                lower = key.lower()
                if lower in HOP_HEADERS or lower in ("accept-encoding", "host", "content-length"):
                    continue
                headers[key] = value
            headers["Host"] = f"127.0.0.1:{BACKEND_PORT}"

            url = f"http://127.0.0.1:{BACKEND_PORT}{self.path}"
            req = urllib.request.Request(url, data=body or None, headers=headers, method=self.command)
            try:
                resp = urllib.request.urlopen(req, timeout=PROXY_TIMEOUT)
            except urllib.error.HTTPError as e:
                resp = e
            payload = resp.read() if self.command != "HEAD" else b""

            self.send_response(resp.status)
            for key, value in resp.headers.items():
                lower = key.lower()
                if lower in HOP_HEADERS or lower in ("content-length", "content-encoding"):
                    continue
                self.send_header(key, value)
            if self.command == "HEAD":
                backend_len = resp.headers.get("Content-Length")
                if backend_len:
                    self.send_header("Content-Length", backend_len)
            elif resp.status not in (204, 304):
                self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if payload:
                self.wfile.write(payload)

            elapsed = time.time() - started
            if elapsed > 5:
                _log(f"慢请求 {self.command} {self.path} -> {resp.status} ({elapsed:.1f}s)")
        except BrokenPipeError:
            pass
        except Exception as e:
            _log(f"代理异常 {self.command} {self.path}: {e}", logging.ERROR)
            try:
                self._send_error(502, f"后端代理异常: {e}")
            except Exception:
                pass
        finally:
            with _active_lock:
                _active_requests -= 1

    def _send_error(self, status: int, message: str) -> None:
        payload = json.dumps({"detail": message}, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    do_GET = _proxy
    do_POST = _proxy
    do_PUT = _proxy
    do_PATCH = _proxy
    do_DELETE = _proxy
    do_OPTIONS = _proxy
    do_HEAD = _proxy


def main() -> None:
    _log(
        f"keeper 启动: :{KEEPER_PORT} -> :{BACKEND_PORT}, idle={IDLE_TIMEOUT}s, "
        f"pin_ttl={PIN_TTL}s, max_rss={MAX_RSS_MB}MB"
    )
    # 启动时若后端残留（例如 keeper 重启），保留不动；空闲计时从 keeper 启动开始。
    server = ThreadingHTTPServer(("0.0.0.0", KEEPER_PORT), ProxyHandler)
    server.daemon_threads = True

    stop_event = threading.Event()
    monitor = threading.Thread(target=_monitor_loop, args=(stop_event,), daemon=True)
    monitor.start()

    def _shutdown(signum, frame):
        _log(f"收到信号 {signum}，keeper 退出")
        stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    try:
        server.serve_forever(poll_interval=1)
    finally:
        stop_event.set()
        server.server_close()
        _log("keeper 已退出")


if __name__ == "__main__":
    main()
