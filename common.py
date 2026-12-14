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

# 停止信号：按任务域隔离，避免「地址更新」和「地址核对」共用同一个事件而互相误停。
# 约定：
#   - ""        全局域：仅在程序退出（on_close）时置位，所有任务都应响应它；
#   - "update"  地址更新域：只由「地址更新」的开始/停止按钮控制；
#   - "verify"  地址核对域：只由「地址核对」的开始/停止按钮控制。
# 底层 check_stop()/safe_sleep() 通过「线程本地 scope」定位当前线程所属模块，
# 因此 address_update / address_verify / qn_client / browser 等既有调用点无需改签名。
_STOP_EVENTS = {"": threading.Event()}
_STOP_EVENTS_LOCK = threading.Lock()
_SCOPE_LOCAL = threading.local()

# 兼容旧代码：全局退出信号（等于 "" 域事件），仅 on_close 置位。
STOP_EVENT = _STOP_EVENTS[""]


def _get_event(scope: str) -> threading.Event:
    key = str(scope or "")
    with _STOP_EVENTS_LOCK:
        ev = _STOP_EVENTS.get(key)
        if ev is None:
            ev = threading.Event()
            _STOP_EVENTS[key] = ev
        return ev


def set_scope(scope: str):
    """把当前线程绑定到某个任务域（update / verify / ""）。须在 worker 线程内调用。"""
    _SCOPE_LOCAL.scope = str(scope or "")


def get_scope() -> str:
    return getattr(_SCOPE_LOCAL, "scope", "")


def stop_event(scope: str | None = None) -> threading.Event:
    """取停止事件；scope 为 None 时使用当前线程绑定的域。"""
    return _get_event(get_scope() if scope is None else scope)


def reset_stop(scope: str | None = None):
    """清除停止信号（开始任务时调用，只影响指定/当前域）。"""
    stop_event(scope).clear()


def request_stop(scope: str | None = None):
    """置位停止信号（停止按钮调用，只影响指定/当前域）。"""
    stop_event(scope).set()


def is_stopped(scope: str | None = None) -> bool:
    """当前域或全局退出信号是否已置位。"""
    ev = stop_event(scope)
    return ev.is_set() or STOP_EVENT.is_set()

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


# 同账号「登录/验证在途」去重（雀手、千牛共用一套）：
# 任一模块决定为某账号登录/验证时先登记「在途」，后到者不再自己重复开一次登录，
# 而是等待先到者完成，然后从 store 同步其刚写回的最新 Cookie 直接复用。
# 这就是「统一登录源」：同一账号同一时刻只有一个登录执行者，其余模块阻塞等待复用，
# 从根本上避免多个线程各自重登、互相把对方刚建立的会话踢下线（重登互踢）。
_LOGIN_EVENTS = {}
_LOGIN_EVENTS_GUARD = threading.Lock()

# 等待在途登录的默认上限（秒）。登录/验证可能含人工环节，给足时间；但必须有上限，
# 避免先到者异常退出后后到者永久卡死。等待过程可被「停止」信号打断。
LOGIN_WAIT_TIMEOUT = 600.0


def login_begin(key: str) -> bool:
    """尝试把某登录域标记为「在途」。已有在途任务时返回 False（表示应由他人登录）。"""
    k = str(key or "")
    with _LOGIN_EVENTS_GUARD:
        if k in _LOGIN_EVENTS:
            return False
        _LOGIN_EVENTS[k] = threading.Event()
        return True


def login_end(key: str):
    """清除「在途」标记并唤醒等待者（必须放在 finally 中调用）。"""
    k = str(key or "")
    with _LOGIN_EVENTS_GUARD:
        ev = _LOGIN_EVENTS.pop(k, None)
    if ev is not None:
        ev.set()


def login_wait(key: str, timeout: float | None = None) -> bool:
    """等待某登录域的在途任务结束。

    返回 True 表示已结束（或本来就没有在途任务），False 表示等待超时。
    等待过程可被「停止」信号打断（抛 TaskStoppedException）。
    timeout 为 None 时使用 LOGIN_WAIT_TIMEOUT。
    """
    k = str(key or "")
    remain = LOGIN_WAIT_TIMEOUT if timeout is None else timeout
    while True:
        with _LOGIN_EVENTS_GUARD:
            ev = _LOGIN_EVENTS.get(k)
        if ev is None:
            return True
        step = 1.0 if remain is None else max(0.0, min(1.0, remain))
        if ev.wait(timeout=step):
            return True
        if is_stopped():
            raise TaskStoppedException()
        if remain is not None:
            remain -= step
            if remain <= 0:
                return False


# ---- 千牛包装（保持原有 API 不变）----
def qn_login_begin(qn: str) -> bool:
    return login_begin(f"qn:{qn}")


def qn_login_end(qn: str):
    login_end(f"qn:{qn}")


def qn_login_wait(qn: str, timeout: float | None = None) -> bool:
    return login_wait(f"qn:{qn}", timeout)


# ---- 雀手包装（新增：与千牛同一套「统一登录源」语义）----
def qz_login_begin(qz: str) -> bool:
    return login_begin(f"qz:{qz}")


def qz_login_end(qz: str):
    login_end(f"qz:{qz}")


def qz_login_wait(qz: str, timeout: float | None = None) -> bool:
    return login_wait(f"qz:{qz}", timeout)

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


def check_stop(scope: str | None = None):
    """检查停止信号：当前线程所属域或全局退出信号置位则抛异常。

    scope 为 None 时使用线程本地域，保证 address_update / address_verify /
    底层浏览器等既有 check_stop() 调用点按各自模块隔离，互不误停。
    """
    if is_stopped(scope):
        raise TaskStoppedException()


def notify(title: str, text: str):
    """投递一条用户可见提示（任意线程调用），由 UI 线程弹窗展示。"""
    try:
        NOTIFY_QUEUE.put_nowait((title, text))
    except Exception:
        pass


def safe_sleep(seconds: float, scope: str | None = None):
    """可被停止信号立即打断的睡眠（响应当前域与全局退出信号）。"""
    ev = stop_event(scope)
    if ev is STOP_EVENT:
        if ev.wait(timeout=seconds):
            raise TaskStoppedException()
        time.sleep(0.05)
        return
    end = time.time() + seconds
    while True:
        if ev.is_set() or STOP_EVENT.is_set():
            raise TaskStoppedException()
        remain = end - time.time()
        if remain <= 0:
            break
        ev.wait(timeout=min(remain, 0.2))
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
