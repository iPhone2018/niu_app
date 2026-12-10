# -*- coding: utf-8 -*-
"""通用运行时组件：日志文件（按天切割）、停止信号、安全睡眠、请求重试。"""

import os
import sys
import threading
import time
from datetime import datetime
from queue import Queue

import requests


class TaskStoppedException(Exception):
    """用户主动停止任务时抛出。"""


# 线程安全的日志队列：保留供 UI/调试监听（界面已不再展示日志面板）
LOG_QUEUE: "Queue[str]" = Queue(maxsize=5000)

# 线程安全的用户提示队列：worker 线程写（弹窗不能跨线程），UI 线程统一弹窗
NOTIFY_QUEUE: "Queue[tuple]" = Queue()

# 全局停止信号
STOP_EVENT = threading.Event()

# 全局浏览器操作锁：同一时刻只允许一个千牛浏览器窗口（串行化，避免多滑块冲突）
BROWSER_LOCK = threading.Lock()

# 雀手重登按账号串行：Monitor 探活重登、业务 ensure_alive 自愈、启动登录与手动登录
# 若并发对同一账号登录，会各自回写 Cookie 快照并互相覆盖（可能造成会话互踢）。
# 这里按账号提供独立锁，不同账号之间仍可并行。
_QZ_RELOGIN_LOCKS = {}
_QZ_RELOGIN_LOCKS_GUARD = threading.Lock()


def qz_relogin_lock(qz: str) -> threading.Lock:
    """取得某个雀手账号的登录互斥锁（按账号粒度，线程安全地按需创建）。"""
    key = str(qz or "")
    with _QZ_RELOGIN_LOCKS_GUARD:
        lock = _QZ_RELOGIN_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _QZ_RELOGIN_LOCKS[key] = lock
        return lock


# 千牛同账号「登录/验证在途」去重：Monitor 自动重登与业务 _trigger_verify 可能同时
# 决定为同一账号开浏览器，BROWSER_LOCK 只保证串行，仍会先后打开两次窗口。
# 这里按账号标记在途任务：后到者等待先到者完成并复用其最新 Cookie，不再重复开窗。
_QN_LOGIN_EVENTS = {}
_QN_LOGIN_GUARD = threading.Lock()


def qn_login_begin(qn: str) -> bool:
    """尝试把某千牛账号标记为「登录/验证在途」。已有在途任务时返回 False。"""
    key = str(qn or "")
    with _QN_LOGIN_GUARD:
        if key in _QN_LOGIN_EVENTS:
            return False
        _QN_LOGIN_EVENTS[key] = threading.Event()
        return True


def qn_login_end(qn: str):
    """清除「在途」标记并唤醒等待者（必须放在 finally 中调用）。"""
    key = str(qn or "")
    with _QN_LOGIN_GUARD:
        ev = _QN_LOGIN_EVENTS.pop(key, None)
    if ev is not None:
        ev.set()


def qn_login_wait(qn: str, timeout: float | None = None) -> bool:
    """等待某千牛账号的在途登录结束。

    返回 True 表示已结束（或本来就没有在途任务），False 表示等待超时。
    等待过程可被「停止」信号打断（抛 TaskStoppedException）。
    """
    key = str(qn or "")
    remain = timeout
    while True:
        with _QN_LOGIN_GUARD:
            ev = _QN_LOGIN_EVENTS.get(key)
        if ev is None:
            return True
        if ev.wait(timeout=1.0):
            return True
        if STOP_EVENT.is_set():
            raise TaskStoppedException()
        if remain is not None:
            remain -= 1.0
            if remain <= 0:
                return False

# 监听日志回调（除队列外，还可注册一个函数，用于调试/命令行）
_LOG_LISTENERS = []

# ==================== 日志文件（按天切割） ====================
# 日志统一保存到程序所在目录下的 log/ 子目录，按天生成 app_YYYY-MM-DD.log。
# 打包成 exe 后（PyInstaller onefile）__file__ 位于临时解包目录，必须改用
# exe 所在目录，否则日志写进临时目录、程序退出即丢失。
if getattr(sys, "frozen", False):
    _BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    # 源码模式：日志统一落在 niu_app/log/ 下（与 store 的 json 同目录），
    # 由 .gitignore 统一排除，不再写到仓库根目录。
    _BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(_BASE_DIR, "log")
_LOG_LOCK = threading.Lock()
_LOG_DATE = ""       # 当前写入的日期（用于按天切换文件）
_LOG_FILE = None     # 当前打开的文件句柄


def _log_path(date_str: str) -> str:
    return os.path.join(LOG_DIR, f"app_{date_str}.log")


def _write_log_file(line: str):
    """按天写入 log/app_YYYY-MM-DD.log，跨天自动切割到新文件。"""
    global _LOG_DATE, _LOG_FILE
    date_str = datetime.now().strftime("%Y-%m-%d")
    with _LOG_LOCK:
        try:
            if date_str != _LOG_DATE or _LOG_FILE is None:
                os.makedirs(LOG_DIR, exist_ok=True)
                if _LOG_FILE is not None:
                    try:
                        _LOG_FILE.close()
                    except Exception:
                        pass
                _LOG_FILE = open(_log_path(date_str), "a", encoding="utf-8")
                _LOG_DATE = date_str
            _LOG_FILE.write(line + "\n")
            _LOG_FILE.flush()
        except Exception:
            pass


def add_log_listener(fn):
    if fn not in _LOG_LISTENERS:
        _LOG_LISTENERS.append(fn)


def log(msg: str):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + str(msg)
    _write_log_file(line)
    try:
        LOG_QUEUE.put_nowait(line)
    except Exception:
        pass
    for fn in _LOG_LISTENERS:
        try:
            fn(line)
        except Exception:
            pass
    print(line, flush=True)


def check_stop():
    if STOP_EVENT.is_set():
        raise TaskStoppedException()


def notify(title: str, text: str):
    """投递一条用户可见提示（任意线程调用），由 UI 线程弹窗展示。"""
    try:
        NOTIFY_QUEUE.put_nowait((title, text))
    except Exception:
        pass


def safe_sleep(seconds: float):
    """可被停止信号立即打断的睡眠。"""
    if STOP_EVENT.wait(timeout=seconds):
        raise TaskStoppedException()
    time.sleep(0.05)


def request_with_retry(session, method, url, max_retry=3, retry_delay=4, **kwargs):
    """带重试的 requests 调用；失败返回 None。"""
    last_err = None
    for attempt in range(1, max_retry + 1):
        check_stop()
        try:
            return session.request(method, url, **kwargs)
        except TaskStoppedException:
            raise
        except requests.exceptions.RequestException as e:
            last_err = e
            log(f"    [!] 请求异常（{attempt}/{max_retry}）: {e}")
            if attempt < max_retry:
                safe_sleep(retry_delay * attempt)
    log(f"    [!] 重试 {max_retry} 次仍失败: {last_err}")
    return None
