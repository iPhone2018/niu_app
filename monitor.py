# -*- coding: utf-8 -*-
"""登录状态定时监测 + 过期自动重登，保证账号长期在线。

- 雀手：每 N 分钟调 getRelationUser 心跳；失效时用登录模块保存的密码自动重登并回写 Cookie。
- 千牛：仅对「已启用店铺绑定的千牛账号」低频只读探测（默认 30 分钟）；探活失败
  （Cookie 过期/命中风控）时，临时自动弹出无痕浏览器重新登录（限时等待），
  成功后回写 Cookie 并自动关闭浏览器。未绑定/停用店铺的千牛账号不轮循、不弹窗。
- 浏览器正被业务任务占用（BROWSER_LOCK 被持有）时跳过千牛自动重登，下一轮再试，
  避免抢占/阻塞业务任务的风控验证窗口。
"""

import threading
import time

import config, store
from common import (BROWSER_LOCK, TaskStoppedException, log, notify,
                    qn_login_begin, qn_login_end, qz_login_begin, qz_login_end)
from qn_client import QnSession
from qz_client import QzClient


class Monitor(threading.Thread):
    def __init__(self, on_change=None):
        super().__init__(daemon=True)
        self._stop = threading.Event()
        self.on_change = on_change
        self._last_qz = 0.0
        self._last_qn = 0.0
        # 自动重登冷却：避免账号/密码错误时每个监测周期都弹窗/重试
        self._last_relogin = {}

    def stop(self):
        self._stop.set()

    def _settings(self):
        return store.get_settings()

    def _relogin_allowed(self, key: str, cooldown: int = 300) -> bool:
        now = time.time()
        if now - self._last_relogin.get(key, 0) < cooldown:
            return False
        self._last_relogin[key] = now
        return True

    def run(self):
        while not self._stop.is_set():
            try:
                # 定时监测始终开启，间隔统一读取「设置」中的默认配置
                s = self._settings()
                now = time.time()
                interval = max(1, int(s.get("monitor_interval_min", 10))) * 60
                if now - self._last_qz >= interval:
                    self._last_qz = now
                    self.check_qz()
                interval = max(1, int(s.get("qn_monitor_interval_min", 30))) * 60
                if now - self._last_qn >= interval:
                    self._last_qn = now
                    self.check_qn()
            except Exception as e:
                log(f"[监测] 异常: {e}")
            self._stop.wait(15)

    def check_qz(self):
        accounts = store.get_qz_accounts()
        for qz in list(accounts.keys()):
            if self._stop.is_set():
                return
            acc = accounts.get(qz, {}) or {}
            pwd = acc.get("password", "")
            if not acc.get("cookies"):
                # 从未登录过：有密码则自动登录一次，否则标记未登录
                if pwd:
                    self._relogin_qz(qz, pwd)
                else:
                    store.set_qz_status(qz, False)
                continue
            state = ""
            try:
                client = QzClient.from_store(qz)
                users = client.get_relation_users()
                state = client.session_state
            except TaskStoppedException:
                # 业务任务停止信号误触发，忽略本轮，不改状态、不重登
                return
            except Exception as e:
                log(f"[监测] 雀手 {qz} 探测异常: {e}")
                users, state = None, "network"
            if users is not None:
                store.set_qz_status(qz, True)
            elif state == "network":
                # 网络抖动/超时不等于会话失效：本轮不改状态、不重登，下一轮再判
                log(f"[监测] 雀手 {qz} 探测网络异常，本轮跳过（不重登、不改状态）")
            elif pwd:
                # 会话失效：自动重登，保证长期在线
                self._relogin_qz(qz, pwd)
            else:
                log(f"[监测] 雀手 {qz} 登录已失效且无密码，无法自动重登")
                store.set_qz_status(qz, False)
        self._notify()

    def _relogin_qz(self, qz: str, pwd: str):
        if not self._relogin_allowed(f"qz:{qz}"):
            log(f"[监测] 雀手 {qz} 近期已尝试自动重登，本轮跳过")
            return
        # 同账号在途去重：业务自愈 / 启动登录 / 手动登录可能正为该账号登录。
        # 与千牛保持一致——拿不到单飞权就本轮跳过，直接复用先到者写回的 Cookie，
        # 绝不并发再登一次（否则两份快照互相覆盖，可能把对方会话踢下线）。
        if not qz_login_begin(qz):
            log(f"[监测] 雀手 {qz} 已有登录在途，本轮跳过自动重登")
            return
        try:
            log(f"[监测] 雀手 {qz} 登录态失效，自动重新登录...")
            client = QzClient()
            if client.login(qz, pwd):
                store.set_qz_cookies(qz, client.session.cookies.get_dict(), True)
                log(f"[+] 雀手 {qz} 自动重登成功，已更新 Cookie")
            else:
                reason = client.last_error or "账号或密码错误"
                log(f"[!] 雀手 {qz} 自动重登失败（{reason}）")
                store.set_qz_status(qz, False, error=reason)
                notify("登录失败",
                       f"雀手  {qz}：{reason}\n请检查账号/密码或稍后重试。")
        except TaskStoppedException:
            return
        except Exception as e:
            log(f"[!] 雀手 {qz} 自动重登异常: {e}")
            store.set_qz_status(qz, False, error=f"重登异常：{e}")
            notify("登录失败", f"雀手  {qz}：自动重登异常（{e}）")
        finally:
            qz_login_end(qz)

    @staticmethod
    def _active_shop_qn_accounts() -> set:
        """返回被「已启用店铺」绑定、需要轮循保活的千牛账号集合（去重）。"""
        data = store.load_store()
        result = set()
        for shops in (data.get("shops") or {}).values():
            for item in (shops or {}).values():
                if not (item or {}).get("enabled", True):
                    continue
                qn = (item.get("qn_account") or "").strip()
                if qn:
                    result.add(qn)
        return result

    def check_qn(self):
        qn_accounts = store.get_qn_accounts()
        active = self._active_shop_qn_accounts()
        chrome = store.get_settings().get("chrome_path", "")
        for qn in list(active):
            if self._stop.is_set():
                return
            acc = qn_accounts.get(qn) or {}
            if not acc:
                # 店铺绑定了尚未配置的千牛账号，跳过
                continue
            if not acc.get("cookies"):
                # Cookie 快照被清空（并非单纯过期）：有密码时同样临时开浏览器登录自愈，
                # 否则运行期会一直停留「未登录」，只有重启或业务触发才能恢复。
                pwd = (acc.get("password") or "").strip()
                if pwd:
                    self._relogin_qn(qn, pwd, chrome, session=None)
                else:
                    store.set_qn_status(qn, False)
                continue
            try:
                sess = QnSession(qn)
                ok = sess.probe(allow_verify=False)
            except TaskStoppedException:
                return
            except Exception as e:
                log(f"[监测] 千牛 {qn} 探测异常: {e}")
                ok = False
                sess = None
            if ok:
                store.set_qn_status(qn, True)
                continue
            # 探活失败：视为登录过期/命中风控，有密码则临时弹无痕浏览器自动重登
            pwd = acc.get("password", "")
            if pwd:
                self._relogin_qn(qn, pwd, chrome,
                                 session=getattr(sess, "session", None))
            else:
                log(f"[监测] 千牛 {qn} 登录已失效且无密码，无法自动重登")
                store.set_qn_status(qn, False)
        self._notify()

    def _relogin_qn(self, qn: str, pwd: str, chrome: str, session=None):
        # 同账号在途去重：业务侧可能正为该账号做验证，避免与监测先后重复开窗
        if not qn_login_begin(qn):
            log(f"[监测] 千牛 {qn} 已有登录/验证在途，本轮跳过自动重登")
            return
        try:
            self._relogin_qn_locked(qn, pwd, chrome, session)
        finally:
            qn_login_end(qn)

    def _relogin_qn_locked(self, qn: str, pwd: str, chrome: str, session=None):
        # 浏览器正被业务任务占用时跳过，避免抢占/阻塞；下轮再试
        if BROWSER_LOCK.locked():
            log(f"[监测] 千牛 {qn} 登录态可能过期，但浏览器正忙，本轮跳过自动重登")
            return
        if not self._relogin_allowed(f"qn:{qn}"):
            log(f"[监测] 千牛 {qn} 近期已尝试自动重登，本轮跳过")
            return
        log("*" * 60)
        log(f"[监测] 千牛 {qn} 登录态失效，自动弹出无痕浏览器重新登录（限时等待）...")
        log("*" * 60)
        try:
            import browser
            from qn_client import _merge_cookies
            # 「store 快照 + 探测会话最新 Cookie」合并注入：若只是风控/需验证
            # （Cookie 其实仍有效），窗口打开即为已登录态，只需完成滑动/短信验证，
            # 不会重复账号密码登录；Cookie 真过期时浏览器会回退到账号密码登录。
            snapshot = (store.get_qn_accounts().get(qn, {}) or {}).get("cookies", []) or []
            jar = getattr(session, "cookies", None) if session is not None else None
            seed = _merge_cookies(snapshot, jar)

            def _latest_seed():
                # 拿到浏览器锁后再取最新快照：排队期间其它登录任务可能已回写新 Cookie
                return _merge_cookies(
                    (store.get_qn_accounts().get(qn, {}) or {}).get("cookies", []) or [],
                    jar)
            # 起始页用「已卖出的宝贝」订单列表页（与业务触发风控的接口页一致），
            # 直开该页会重新发起订单接口、稳定复现滑块/短信；若用工作台首页，首页
            # 不发起订单接口，只会「打开即已登录」直接导出旧 Cookie，滑块不触发、
            # 风控不解除，下一轮探活又失败，表现为按周期反复弹窗。
            ok = browser.verify_account(qn, pwd, chrome, wait_timeout=300,
                                        seed_cookies=seed,
                                        start_url=config.DEFAULT_VERIFY_URL,
                                        seed_provider=_latest_seed)
        except TaskStoppedException:
            log(f"[监测] 千牛 {qn} 自动重登被停止信号中断，本轮跳过")
            return
        except Exception as e:
            log(f"[!] 千牛 {qn} 自动重登异常: {e}")
            ok = False
        if ok:
            log(f"[+] 千牛 {qn} 自动重登成功，已更新 Cookie 并自动关闭浏览器")
            store.set_qn_status(qn, True)
        else:
            reason = "自动登录/验证未成功（可能超时、账号密码错误或被风控拒绝）"
            log(f"[!] 千牛 {qn} 自动重登未成功（等待超时或登录失败），已关闭浏览器")
            store.set_qn_status(qn, False, error=reason)
            notify("登录失败", f"千牛  {qn}：{reason}")

    def _notify(self):
        if self.on_change:
            try:
                self.on_change()
            except Exception:
                pass
