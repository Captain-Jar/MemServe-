"""裸机开发期内存看门狗（02-整体架构设计.md §5 D9 三档运行形态配套脚本）。

理由：三档形态下日常开发在裸机（uv venv + uvicorn），没有容器的 OOM 保护；
开发机物理内存 15.7 GB，服务内存泄漏会拖垮整机。本脚本显式兜住该风险：
每 30 秒检查服务子进程 RSS，超过 1.5 GB 时记录日志并重启子进程；
子进程意外退出同样自动重启（两次启动最小间隔 5 秒，防重启风暴）。

用法（项目根目录、裸机 venv 内）：
    python scripts/dev_watchdog.py -- memserve serve
    python scripts/dev_watchdog.py --threshold-mb 1536 --interval 30 --log-file data/watchdog.log -- python -m memserve serve

口径与限制：
- 仅监控直接子进程的 RSS（uvicorn 单进程单 worker 模型，与架构 D2 一致）；
- 仅用标准库：Windows 经 GetProcessMemoryInfo 读工作集，Linux 读 /proc/<pid>/status；
- 阈值 / 周期为开发期运维参数，不属于需求 33 项业务配置。
"""

import argparse
import ctypes
import logging
import subprocess
import sys
import time

logger = logging.getLogger("dev_watchdog")

# 两次启动的最小间隔（秒），防止子进程起不来时的重启风暴
MIN_RESTART_INTERVAL = 5


def _rss_bytes_windows(pid):
    """Windows：读进程工作集（WorkingSetSize，即任务管理器口径的 RSS）。"""
    from ctypes import wintypes

    class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    # PROCESS_QUERY_INFORMATION | PROCESS_VM_READ
    handle = ctypes.windll.kernel32.OpenProcess(0x0400 | 0x0010, False, pid)
    if not handle:
        return None
    try:
        counters = PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(counters)
        ok = ctypes.windll.psapi.GetProcessMemoryInfo(
            handle, ctypes.byref(counters), counters.cb
        )
        return int(counters.WorkingSetSize) if ok else None
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def _rss_bytes_linux(pid):
    """Linux：读 /proc/<pid>/status 的 VmRSS（kB → 字节）。"""
    try:
        with open(f"/proc/{pid}/status", encoding="ascii") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) * 1024
    except OSError:
        return None
    return None


def rss_bytes(pid):
    """跨平台取 RSS；进程不存在或无权限时返回 None。"""
    if sys.platform == "win32":
        return _rss_bytes_windows(pid)
    return _rss_bytes_linux(pid)


def _stop(proc):
    """终止子进程：先 terminate，5 秒不退则 kill。"""
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def watch(cmd, threshold_mb, interval, log_file):
    # Windows 控制台默认 GBK，统一重配为 UTF-8，避免中文日志乱码
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    handlers = [logging.StreamHandler()]
    if log_file:
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers,
    )
    threshold = threshold_mb * 1024 * 1024
    logger.info(
        "看门狗启动：阈值 %d MB / 周期 %d s / 命令 %s", threshold_mb, interval, cmd
    )
    try:
        while True:
            started = time.monotonic()
            proc = subprocess.Popen(cmd)
            logger.info("服务子进程已启动 pid=%d", proc.pid)
            while True:
                time.sleep(interval)
                code = proc.poll()
                if code is not None:
                    logger.warning("服务子进程退出 code=%s，准备重启", code)
                    break
                rss = rss_bytes(proc.pid)
                if rss is None:
                    logger.warning("无法读取 pid=%d 的 RSS（进程可能已消失），准备重启", proc.pid)
                    break
                if rss > threshold:
                    logger.warning(
                        "RSS %.1f MB 超过阈值 %d MB（疑似内存泄漏），记录并重启 pid=%d",
                        rss / 1024 / 1024, threshold_mb, proc.pid,
                    )
                    _stop(proc)
                    break
            # 防重启风暴：距上次启动不足最小间隔时补足等待
            elapsed = time.monotonic() - started
            if elapsed < MIN_RESTART_INTERVAL:
                time.sleep(MIN_RESTART_INTERVAL - elapsed)
    except KeyboardInterrupt:
        logger.info("看门狗收到中断，终止服务子进程后退出")
        _stop(proc)


def main():
    parser = argparse.ArgumentParser(description="裸机开发期内存看门狗（D9）")
    parser.add_argument("--threshold-mb", type=int, default=1536, help="RSS 阈值（MB），默认 1536")
    parser.add_argument("--interval", type=int, default=30, help="检查周期（秒），默认 30")
    parser.add_argument("--log-file", default=None, help="附加日志文件路径（可选，UTF-8）")
    parser.add_argument("cmd", nargs=argparse.REMAINDER, help="-- 之后为服务启动命令")
    args = parser.parse_args()
    cmd = args.cmd[1:] if args.cmd and args.cmd[0] == "--" else args.cmd
    if not cmd:
        parser.error("缺少服务启动命令，用法：python scripts/dev_watchdog.py -- memserve serve")
    watch(cmd, args.threshold_mb, args.interval, args.log_file)


if __name__ == "__main__":
    main()
