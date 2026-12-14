# -*- coding: utf-8 -*-
"""持久化存储：账号、店铺、千牛映射、cookie 快照、设置（纯文本 JSON）。"""

import contextlib
import json
import os
import threading

import config

try:
    from filelock import FileLock
    _FILE_LOCK = FileLock(config.STORE_LOCK_FILE, timeout=10)
except Exception:  # filelock 不可用时退化为进程内锁
    _FILE_LOCK = contextlib.nullcontext()

_THREAD_LOCK = threading.RLock()


def _default_store() -> dict:
    return {
        "qz_accounts": {},
        "qn_accounts": {},
        "shops": {},
        "settings": {
            "chrome_path": "",
            "monitor_interval_min": 10,
            "qn_monitor_interval_min": 30,
            "llm": {
                "base_url": "https://api.openai.com/v1",
                "api_key": "",
                "model": "gpt-4o-mini",
            },
        },
    }


def _migrate_legacy(data: dict) -> dict:
    """兼容旧 account_store.json：qz/qn/qz_shops。"""
    legacy_path = config.LEGACY_STORE_FILE
    if not os.path.exists(legacy_path):
        return data
    try:
        with open(legacy_path, "r", encoding="utf-8") as f:
            legacy = json.load(f)
    except Exception:
        return data

    for acc, pwd in (legacy.get("qz") or {}).items():
        data["qz_accounts"].setdefault(acc, {})
        data["qz_accounts"][acc].setdefault("password", pwd)
        data["qz_accounts"][acc].setdefault("cookies", {})
        data["qz_accounts"][acc].setdefault("login_ok", False)
        data["qz_accounts"][acc].setdefault("last_check", "")

    for acc, pwd in (legacy.get("qn") or {}).items():
        data["qn_accounts"].setdefault(acc, {})
        data["qn_accounts"][acc].setdefault("password", pwd)
        data["qn_accounts"][acc].setdefault("cookies", [])
        data["qn_accounts"][acc].setdefault("cookie_ts", "")
        data["qn_accounts"][acc].setdefault("login_ok", False)
        data["qn_accounts"][acc].setdefault("last_check", "")
        data["qn_accounts"][acc].setdefault("port", 0)
        data["qn_accounts"][acc].setdefault("profile_dir", "")

    for qz, shops in (legacy.get("qz_shops") or {}).items():
        if isinstance(shops, str):
            shops = [shops] if shops else []
        data["shops"].setdefault(qz, {})
        for name in shops:
            data["shops"][qz].setdefault(
                name, {"shopId": "", "qn_account": "", "enabled": True}
            )
    return data


def load_store() -> dict:
    with _THREAD_LOCK:
        if not os.path.exists(config.STORE_FILE):
            data = _migrate_legacy(_default_store())
            _write(data)
            return data
        try:
            with open(config.STORE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = _default_store()
        # 补齐缺省字段
        base = _default_store()
        for k, v in base.items():
            data.setdefault(k, v)
        for k, v in base["settings"].items():
            data["settings"].setdefault(k, v)
        return data


def _write(data: dict):
    tmp = config.STORE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    if os.path.exists(config.STORE_FILE):
        os.replace(tmp, config.STORE_FILE)
    else:
        os.rename(tmp, config.STORE_FILE)


def save_store(data: dict):
    with _THREAD_LOCK, _FILE_LOCK:
        _write(data)


# ==================== 便捷读写 ====================

def update(mutator):
    """读-改-写 原子封装。mutator(store) 就地修改。"""
    with _THREAD_LOCK, _FILE_LOCK:
        data = load_store()
        mutator(data)
        _write(data)
        return data


def get_qz_accounts() -> dict:
    return load_store().get("qz_accounts", {})


def get_logged_in_qz_accounts() -> dict:
    """仅返回在登录模块中登录成功的雀手账号。"""
    return {k: v for k, v in get_qz_accounts().items() if v.get("login_ok")}


def get_qn_accounts() -> dict:
    return load_store().get("qn_accounts", {})


def get_logged_in_qn_accounts() -> dict:
    """仅返回在登录模块中登录成功的千牛账号。"""
    return {k: v for k, v in get_qn_accounts().items() if v.get("login_ok")}


def get_shops(qz: str) -> dict:
    return load_store().get("shops", {}).get(qz, {})


def get_settings() -> dict:
    return load_store().get("settings", {})


# ==================== Cookie 版本号（统一登录源的核心） ====================
# 设计：所有模块都从 store 读取 Cookie 快照，但各自把 Cookie 复制进内存会话。
# 一旦某个线程完成登录/验证并调用 set_*_cookies 写回快照，这里的版本号递增；
# 其它仍在运行的模块据此判断「快照已被刷新」，直接 `reload` 复用最新 Cookie，
# 而不是拿旧会话再探测/再登录，从而避免同一账号被多线程反复重登互踢
# （新登录把旧会话踢下线 → 旧会话探测失败 → 又触发登录 → 再踢回去）。
_COOKIE_VER = {}
_COOKIE_VER_LOCK = threading.Lock()
_COOKIE_VER_SEQ = 0


def _bump_cookie_ver(kind: str, name: str) -> int:
    """递增并返回某账号的 Cookie 版本号（kind: "qz" / "qn"）。"""
    global _COOKIE_VER_SEQ
    with _COOKIE_VER_LOCK:
        _COOKIE_VER_SEQ += 1
        _COOKIE_VER[(kind, str(name))] = _COOKIE_VER_SEQ
        return _COOKIE_VER_SEQ


def get_qz_cookies_ver(qz: str) -> int:
    with _COOKIE_VER_LOCK:
        return _COOKIE_VER.get(("qz", str(qz)), 0)


def get_qn_cookies_ver(qn: str) -> int:
    with _COOKIE_VER_LOCK:
        return _COOKIE_VER.get(("qn", str(qn)), 0)


def set_qz_password(qz: str, password: str):
    def m(d):
        d["qz_accounts"].setdefault(qz, {})
        d["qz_accounts"][qz]["password"] = password
        d["qz_accounts"][qz].setdefault("cookies", {})
        d["qz_accounts"][qz].setdefault("login_ok", False)
        d["qz_accounts"][qz].setdefault("last_check", "")
        d["shops"].setdefault(qz, {})
    update(m)


def set_qz_cookies(qz: str, cookies: dict, login_ok: bool = True):
    def m(d):
        d["qz_accounts"].setdefault(qz, {})
        d["qz_accounts"][qz]["cookies"] = cookies or {}
        d["qz_accounts"][qz]["login_ok"] = login_ok
        d["qz_accounts"][qz]["last_check"] = _now()
        if login_ok:
            d["qz_accounts"][qz]["login_fail"] = False
            d["qz_accounts"][qz]["last_error"] = ""
    update(m)
    # 写回 Cookie 快照 = 产生新会话：递增版本号，通知其它模块同步复用
    if login_ok:
        _bump_cookie_ver("qz", qz)


def set_qz_status(qz: str, login_ok: bool, error: str = None):
    """更新雀手登录状态。

    - login_ok=True：清空失败标记；
    - login_ok=False 且带 error：记为「登录失败」并保存原因（界面据此显示）；
    - login_ok=False 且无 error：普通未登录（不标记为登录失败）。
    """
    def m(d):
        acc = d["qz_accounts"].setdefault(qz, {})
        acc["login_ok"] = login_ok
        acc["last_check"] = _now()
        if login_ok:
            acc["login_fail"] = False
            acc["last_error"] = ""
        elif error:
            acc["login_fail"] = True
            acc["last_error"] = str(error)
        else:
            acc["login_fail"] = False
            acc["last_error"] = ""
    update(m)


def set_qn_account(qn: str, password: str):
    """保存千牛账号密码。

    配置不等于登录：这里只保存账号密码，并把该账号重置为「未登录」状态、
    清除上一次的失败提示，界面因此显示「未登录」，需要再点「登录/验证千牛」
    才算真正登录。Cookie 快照保留（旧 Cookie 仍有效时，验证可直接以登录态打开）。
    """
    def m(d):
        acc = d["qn_accounts"].setdefault(qn, {})
        acc["password"] = password
        acc.setdefault("cookies", [])
        acc.setdefault("cookie_ts", "")
        acc.setdefault("port", 0)
        acc.setdefault("profile_dir", "")
        # 配置动作本身不产生登录态
        acc["login_ok"] = False
        acc["login_fail"] = False
        acc["last_error"] = ""
        acc["last_check"] = _now()
    update(m)


def set_qn_cookies(qn: str, cookies: list, login_ok: bool = True):
    def m(d):
        d["qn_accounts"].setdefault(qn, {})
        d["qn_accounts"][qn]["cookies"] = cookies or []
        d["qn_accounts"][qn]["cookie_ts"] = _now()
        d["qn_accounts"][qn]["login_ok"] = login_ok
        d["qn_accounts"][qn]["last_check"] = _now()
        if login_ok:
            d["qn_accounts"][qn]["login_fail"] = False
            d["qn_accounts"][qn]["last_error"] = ""
    update(m)
    # 写回 Cookie 快照 = 产生新会话：递增版本号，通知其它模块同步复用
    if login_ok:
        _bump_cookie_ver("qn", qn)


def set_qn_status(qn: str, login_ok: bool, error: str = None):
    """更新千牛登录状态（语义同 set_qz_status）。"""
    def m(d):
        acc = d["qn_accounts"].setdefault(qn, {})
        acc["login_ok"] = login_ok
        acc["last_check"] = _now()
        if login_ok:
            acc["login_fail"] = False
            acc["last_error"] = ""
        elif error:
            acc["login_fail"] = True
            acc["last_error"] = str(error)
        else:
            acc["login_fail"] = False
            acc["last_error"] = ""
    update(m)


def set_qn_runtime(qn: str, port: int = None, profile_dir: str = None):
    def m(d):
        d["qn_accounts"].setdefault(qn, {})
        if port is not None:
            d["qn_accounts"][qn]["port"] = int(port)
        if profile_dir is not None:
            d["qn_accounts"][qn]["profile_dir"] = profile_dir
    update(m)


def upsert_shop(qz: str, shop_name: str, shop_id: str = "", qn_account: str = None,
                enabled: bool = True):
    def m(d):
        d["shops"].setdefault(qz, {})
        item = d["shops"][qz].setdefault(
            shop_name, {"shopId": "", "qn_account": "", "enabled": True}
        )
        if shop_id:
            item["shopId"] = str(shop_id)
        if qn_account is not None:
            item["qn_account"] = qn_account
        item["enabled"] = enabled
    update(m)


def remove_shop(qz: str, shop_name: str):
    def m(d):
        d["shops"].setdefault(qz, {}).pop(shop_name, None)
    update(m)


def remove_qz(qz: str):
    def m(d):
        d["qz_accounts"].pop(qz, None)
        d["shops"].pop(qz, None)
    update(m)


def get_shop_ids(qz: str, shop_name: str) -> list:
    item = get_shops(qz).get(shop_name, {})
    sid = str(item.get("shopId", "")).strip()
    return [sid] if sid else []


def set_settings(**kwargs):
    def m(d):
        d.setdefault("settings", {})
        d["settings"].update(kwargs)
    update(m)


def set_llm_settings(base_url: str = None, api_key: str = None, model: str = None):
    def m(d):
        d.setdefault("settings", {}).setdefault("llm", {})
        if base_url is not None:
            d["settings"]["llm"]["base_url"] = base_url
        if api_key is not None:
            d["settings"]["llm"]["api_key"] = api_key
        if model is not None:
            d["settings"]["llm"]["model"] = model
    update(m)


def save_settings_bundle(chrome_path: str = None, monitor_interval_min: int = None,
                         qn_monitor_interval_min: int = None,
                         llm_base_url: str = None, llm_api_key: str = None,
                         llm_model: str = None):
    """一次性原子写入全部设置，保证保存后下次启动/打开设置能读到同一份数据。

    与分别调用 set_settings / set_llm_settings 相比，只做一次读-改-写，
    避免两次写入之间出现部分成功、部分失败或并发覆盖。
    """
    def m(d):
        s = d.setdefault("settings", {})
        if chrome_path is not None:
            s["chrome_path"] = chrome_path
        if monitor_interval_min is not None:
            s["monitor_interval_min"] = int(monitor_interval_min)
        if qn_monitor_interval_min is not None:
            s["qn_monitor_interval_min"] = int(qn_monitor_interval_min)
        llm = s.setdefault("llm", {})
        if llm_base_url is not None:
            llm["base_url"] = llm_base_url
        if llm_api_key is not None:
            llm["api_key"] = llm_api_key
        if llm_model is not None:
            llm["model"] = llm_model
    update(m)


def _now() -> str:
    import time
    return time.strftime("%Y-%m-%d %H:%M:%S")
