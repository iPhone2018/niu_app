# -*- coding: utf-8 -*-
"""千牛（淘宝卖家）客户端：cookie 会话、风控守卫、按需浏览器验证、地址相关接口。"""

import hashlib
import json
import re
import threading
import time
import urllib.parse

import requests

import config, store
from common import (check_stop, log, qn_login_begin, qn_login_end,
                    qn_login_wait, safe_sleep)

# ==================== 风控特征 ====================
_RISK_STRONG = (
    "rgv587", "x5sec", "_____tmd_____", "punish",
    "fail_sys_user_validate", "fail_sys_illegal_access",
    "havanalogin", "login.taobao.com",
)
_RISK_WEAK = (
    "亲，访问受限了", "访问受限", "请完成验证", "滑动验证", "滑块验证",
    "安全验证", "身份验证", "验证码",
)
_RISK_TOKEN = (
    "fail_sys_token_exoired", "fail_sys_token_expired", "fail_sys_token_empty", "令牌过期",
)
# 「明确的拒绝/需交互验证」强特征（不含 login.taobao.com / havanalogin 这类登录失效
# 特征）：命中即在登录失效/HTTP 401-403/登录跳转判定之前识别，避免 punish/deny 页
# 因同时带 403 或 login 字样被误判为「登录过期」而触发无谓重登。
_RISK_DENY = (
    "punish", "_____tmd_____", "x5sec", "rgv587",
    "fail_sys_user_validate", "fail_sys_illegal_access",
    "亲，访问被拒绝", "访问被拒绝",
)


class NeedVerifyException(Exception):
    def __init__(self, info: dict):
        super().__init__(info.get("reason", "需要人工验证"))
        self.info = info


# 单次业务调用里，连续弹浏览器验证的最大轮数。滑块在浏览器窗口内本身会无限重试，
# 这里只是防止「拒绝页/超时」等无法完成时无限弹窗，超过即放弃本轮由上层任务重试。
_MAX_VERIFY_ROUNDS = 8


# ==================== 同账号接口调用节流 ====================
# 同一千牛账号连续调用接口过密，会把风控从「给滑块」升级为「链接拒绝(deny)」。
# 节流统一放在 QnSession.guarded（所有千牛接口的唯一出口）里，分两级：
#   1) 订单列表查询（asyncSold.htm）：间隔 config.QN_ORDER_QUERY_MIN_INTERVAL 秒。
#      这是实测唯一会把风控升级为 deny 的接口（0.5s × 约 40 次即触发），最保守。
#   2) 其它千牛接口（地址解析、地址列表、退货地址更新、mtop 修改订单地址、
#      回查校验、登录态探测）：间隔 config.QN_API_MIN_INTERVAL 秒。
# 两级按账号独立累计，取更严格的那个约束。
_QN_API_MIN_INTERVAL = float(
    getattr(config, "QN_API_MIN_INTERVAL",
            getattr(config, "QN_QUERY_MIN_INTERVAL", 0)) or 0)
_QN_ORDER_QUERY_MIN_INTERVAL = float(
    getattr(config, "QN_ORDER_QUERY_MIN_INTERVAL",
            getattr(config, "QN_API_MIN_INTERVAL", 0)) or 0)
_qn_last_query_ts = {}        # 账号 -> 上次任意接口调用时间
_qn_last_order_query_ts = {}  # 账号 -> 上次订单列表查询时间
_qn_throttle_lock = threading.Lock()


def _wait_query_interval(qn: str, order_query: bool = False):
    """同账号接口节流：按调用类型等待到最小间隔（可被停止信号打断）。

    order_query=True 表示调用的是订单列表查询接口，需同时满足订单查询的
    更长间隔；False 表示其它千牛接口，只需满足通用接口间隔。
    """
    base = _QN_API_MIN_INTERVAL
    strict = _QN_ORDER_QUERY_MIN_INTERVAL if order_query else 0.0
    if base <= 0 and strict <= 0:
        return
    logged = False
    while True:
        with _qn_throttle_lock:
            now = time.time()
            gap_base = (_qn_last_query_ts.get(qn, 0.0) + base - now) if base > 0 else 0.0
            gap_strict = ((_qn_last_order_query_ts.get(qn, 0.0) + strict - now)
                          if strict > 0 else 0.0)
            gap = max(gap_base, gap_strict)
            if gap <= 0:
                _qn_last_query_ts[qn] = now
                if order_query:
                    _qn_last_order_query_ts[qn] = now
                return
            wait_s = strict if gap_strict >= gap_base else base
        if not logged:
            label = "订单查询" if order_query else "接口"
            log(f"    [*] 千牛 {qn} {label}节流：距上次调用不足 {wait_s:g} 秒，"
                f"等待 {gap:.1f} 秒")
            logged = True
        safe_sleep(gap)


def _merge_cookies(snapshot, jar):
    """以 store 快照为底（保留 httpOnly/secure/sameSite 属性），
    用触发会话的最新 Cookie 覆盖同名项。

    requests 会话在触发风控的那次响应里，服务端往往已通过 Set-Cookie 下发新的
    风控/会话凭证（如 x5sec）。若只注入 store 里的旧快照，浏览器会话与服务端
    刚下发的凭证对不上，打开就是普通页面、拿不到滑块。这里把「快照 + 触发会话
    最新值」合并后注入，验证窗口才能稳定复现需要完成的滑块/短信。
    """
    merged = {}

    def _snap_key(c):
        return (c.get("name"), c.get("domain", "") or "", c.get("path", "/") or "/")

    for c in (snapshot or []):
        try:
            merged[_snap_key(c)] = dict(c)
        except Exception:
            continue

    try:
        jar_items = list(jar) if jar is not None else []
    except Exception:
        jar_items = []
    for c in jar_items:
        try:
            k = (c.name, c.domain or "", c.path or "/")
            base = merged.get(k, {})
            item = {
                "name": c.name, "value": c.value,
                "domain": c.domain or base.get("domain", ""),
                "path": c.path or "/",
                "httpOnly": base.get("httpOnly", False),
                "secure": bool(getattr(c, "secure", False)) or base.get("secure", False),
            }
            if getattr(c, "expires", None):
                item["expires"] = c.expires
            ss = base.get("sameSite")
            if ss:
                item["sameSite"] = ss
            merged[k] = item
        except Exception:
            continue
    return list(merged.values())


def _resp_text(resp) -> str:
    try:
        return resp.text or ""
    except Exception:
        return ""


_LOG_PHONE_RE = re.compile(r"1[3-9]\d{9}")


def _mask_mobile(value) -> str:
    """日志脱敏：手机号仅保留前 3 位与后 4 位。"""
    p = str(value or "").strip()
    if len(p) < 7:
        return p
    return f"{p[:3]}****{p[-4:]}"


def _mask_log_text(text: str) -> str:
    """日志脱敏：把文本里出现的手机号替换为脱敏形式。"""
    return _LOG_PHONE_RE.sub(lambda m: _mask_mobile(m.group(0)), str(text or ""))


def _log_snippet(text: str, limit: int = 800) -> str:
    """日志展示响应体：压成单行并截断，避免刷屏。"""
    s = _mask_log_text(text).replace("\r", " ").replace("\n", " ").strip()
    if len(s) <= limit:
        return s
    return s[:limit] + f"...(共 {len(s)} 字)"


def _parse_jsonp(text: str) -> dict:
    """解析 mtop 的 JSONP 响应体。

    正常为 ``mtopjsonpNN({...})``；剥离外层回调后按 JSON 解析。若本身即为
    纯 JSON（``{...}``）则直接解析。解析失败抛异常，由调用方处理。
    """
    s = (text or "").strip()
    if not s:
        return {}
    if not s.startswith("{"):
        i, j = s.find("("), s.rfind(")")
        if i != -1 and j > i:
            s = s[i + 1:j]
    return json.loads(s)


def _extract_verify_url(text: str, parsed=None) -> str:
    if isinstance(parsed, dict):
        data = parsed.get("data")
        if isinstance(data, dict):
            for k in ("url", "redirectUrl", "redirectURL"):
                v = data.get(k)
                if isinstance(v, str) and v.startswith("http"):
                    return v.replace("\\/", "/")
        for k in ("url", "redirectUrl", "redirectURL"):
            v = parsed.get(k)
            if isinstance(v, str) and v.startswith("http"):
                return v.replace("\\/", "/")
    if not text:
        return ""
    norm = text.replace("\\/", "/").replace("&amp;", "&")
    for m in re.finditer(r'https?://[^\s"\'<>\\]+', norm):
        u = m.group(0)
        low = u.lower()
        if any(k in low for k in ("punish", "_____tmd_____", "x5sec",
                                  "login.taobao.com", "havanalogin")):
            return u
    return ""


def detect_risk_control(resp, expect_json: bool = False):
    text = _resp_text(resp)
    low = text.lower()
    ctype = (resp.headers.get("Content-Type", "") or "").lower()
    status = resp.status_code
    final_url = (getattr(resp, "url", "") or "").lower()

    parsed = None
    if "json" in ctype or text.lstrip().startswith("{"):
        try:
            parsed = resp.json()
        except Exception:
            parsed = None

    verify_url = _extract_verify_url(text, parsed)

    for marker in _RISK_TOKEN:
        if marker in low:
            return {"kind": "token", "reason": marker, "verify_url": ""}

    # 先识别「明确拒绝/需验证」强特征（punish、x5sec、访问被拒绝 等），再判登录失效、
    # HTTP 401/403/419 与登录跳转：避免 deny 页被误判为 kind=login 而触发无谓重登。
    # 已成功返回业务数据的响应（mainOrders/success/data）不参与该判定。
    success_json_like = isinstance(parsed, dict) and (
        "mainOrders" in parsed
        or parsed.get("success") is True
        or isinstance(parsed.get("data"), (dict, list))
    )
    if not success_json_like:
        for marker in _RISK_DENY:
            if marker in low:
                return {"kind": "deny", "reason": marker, "verify_url": verify_url}

    if "fail_sys_session_expired" in low or "session expired" in low:
        return {"kind": "login", "reason": "登录态已失效", "verify_url": verify_url}
    if status in (401, 403, 419):
        return {"kind": "login", "reason": f"HTTP {status}", "verify_url": verify_url}
    if "login" in final_url and "taobao" in final_url:
        return {"kind": "login", "reason": "被重定向到登录页", "verify_url": verify_url}
    if status in (301, 302, 303, 307, 308):
        loc = (resp.headers.get("Location", "") or "").lower()
        if "login" in loc or "passport" in loc:
            return {"kind": "login", "reason": "被重定向到登录页", "verify_url": verify_url}

    success_json = False
    if isinstance(parsed, dict):
        ret = parsed.get("ret")
        if isinstance(ret, list):
            joined = " ".join(str(r) for r in ret).lower()
            for marker in _RISK_STRONG + _RISK_WEAK:
                if marker in joined:
                    return {"kind": "manual", "reason": joined, "verify_url": verify_url}
            for marker in _RISK_TOKEN:
                if marker in joined:
                    return {"kind": "token", "reason": joined, "verify_url": ""}
        for k in ("rgv587_flag", "x5sec", "punish"):
            if parsed.get(k):
                return {"kind": "manual", "reason": f"JSON字段 {k}", "verify_url": verify_url}
        data = parsed.get("data")
        if isinstance(data, dict):
            u = data.get("url")
            if isinstance(u, str) and u.startswith("http"):
                dl = u.lower()
                if any(k in dl for k in ("punish", "_____tmd_____", "x5sec", "login")):
                    return {"kind": "login" if "login" in dl else "manual",
                            "reason": "接口返回验证/登录URL", "verify_url": u}
        success_json = (("mainOrders" in parsed) or (parsed.get("success") is True) or bool(data))

    for marker in _RISK_STRONG:
        if marker in low:
            return {"kind": "manual", "reason": marker, "verify_url": verify_url}
    if not success_json:
        for marker in _RISK_WEAK:
            if marker in low:
                return {"kind": "manual", "reason": marker, "verify_url": verify_url}
    if expect_json and status < 500 and text.lstrip().startswith("<"):
        return {"kind": "manual", "reason": "接口返回 HTML（可能为验证页）", "verify_url": verify_url}
    return None


# ==================== 千牛会话 ====================

class QnSession:
    """基于已保存 cookie 快照的 requests 会话，遇风控时按需拉起浏览器人工验证。"""

    def __init__(self, qn: str):
        self.qn = qn
        self.session = requests.Session()
        # 最近一次浏览器验证的结局："ok" / "deny" / "fail" / ""，供 guarded 区分
        # 「验证窗口里是拒绝页（应转递增退避探测）」与「验证未完成（可重开窗口）」。
        self.last_verify_outcome = ""
        # 本会话已同步到的 Cookie 版本号；store 版本更新即代表快照被其它模块刷新
        self._cookies_ver = 0
        self.reload_cookies()

    def reload_cookies(self):
        acc = store.get_qn_accounts().get(self.qn, {}) or {}
        cookies = acc.get("cookies", []) or []
        self.session.cookies.clear()
        for c in cookies:
            try:
                self.session.cookies.set(
                    c["name"], c["value"],
                    domain=c.get("domain", ""), path=c.get("path", "/"),
                )
            except Exception:
                continue
        self._cookies_ver = store.get_qn_cookies_ver(self.qn)

    def has_cookies(self) -> bool:
        return len(self.session.cookies) > 0

    def _sync_if_newer(self) -> bool:
        """store 中的 Cookie 快照若已被其它模块刷新，则同步到本会话。

        返回 True 表示发生了同步（本会话已换成最新 Cookie）。这是「统一登录源」的
        关键：别的线程登录/验证成功后本会话不再用旧 Cookie 重新触发验证，而是直接
        复用最新 Cookie 继续调用接口。
        """
        if not self.qn:
            return False
        ver = store.get_qn_cookies_ver(self.qn)
        if ver and ver != self._cookies_ver:
            self.reload_cookies()
            log(f"[*] 千牛 {self.qn} 已同步其它模块刷新后的最新 Cookie")
            return True
        return False

    # ---------- 风控守卫 ----------
    def guarded(self, send_fn, purpose: str, expect_json: bool = False,
                verify_url: str = "", allow_verify: bool = True,
                order_query: bool = False):
        token_retry = 0
        wait_round = 0
        deny_backoff_step = 0

        def _deny_wait(step_idx: int, reason: str) -> int:
            """拒绝态：按 config.RISK_DENY_BACKOFF 递增退避后重新探测（末位重复）。

            拒绝页没有任何可完成的验证控件，唯一可行的处置是「等待 + 探测」，
            直到风控自然解除再继续执行；等待可被「停止」信号立即打断。
            """
            steps = getattr(config, "RISK_DENY_BACKOFF", (60,)) or (60,)
            wait = steps[min(step_idx, len(steps) - 1)]
            log(f"    [风控拒绝] {purpose} 第 {step_idx + 1} 次被拒绝（{reason}），"
                f"{wait} 秒后重新探测（递增退避，可点停止打断）...")
            safe_sleep(wait)
            return step_idx + 1

        while True:
            check_stop()
            # 统一登录源：若其它模块已重登并刷新了 store 快照，先换用最新 Cookie，
            # 避免本会话用旧 Cookie 再次触发验证/登录而互相踢下线。
            self._sync_if_newer()
            # 账号级接口节流：guarded 是所有千牛接口的唯一出口，这里一处生效
            # 即覆盖全部接口（含重试/回查/探测）。订单列表查询走更严格的间隔。
            _wait_query_interval(self.qn, order_query=order_query)
            try:
                resp = send_fn(self.session)
            except Exception as e:
                if wait_round:
                    log(f"    [等待验证] 请求异常（{e}），5 秒后重试...")
                    safe_sleep(5)
                    continue
                raise
            info = detect_risk_control(resp, expect_json)
            if not info:
                if wait_round or deny_backoff_step:
                    log(f"[+] ✅ 风控已解除，{purpose} 继续执行")
                return resp

            kind = info.get("kind")
            if kind == "deny":
                # 「链接拒绝」页没有任何可完成的验证控件，打开浏览器也无济于事；
                # 直接进入递增退避探测，解除后自动继续原请求。
                if not allow_verify:
                    raise NeedVerifyException(info)
                deny_backoff_step = _deny_wait(deny_backoff_step, info.get("reason"))
                continue
            if kind == "token" and token_retry < 3:
                token_retry += 1
                log(f"    [*] mtop Token 失效（{info['reason']}），自动重试 {token_retry}/3")
                safe_sleep(1)
                continue

            if not allow_verify:
                raise NeedVerifyException(info)

            wait_round += 1
            if wait_round > _MAX_VERIFY_ROUNDS:
                log(f"[!] 连续 {_MAX_VERIFY_ROUNDS} 次弹窗验证仍未通过"
                    f"（{info.get('reason')}），本轮放弃，稍后任务重试")
                raise NeedVerifyException(info)
            if wait_round == 1:
                log("!" * 60)
                log(f"[!] ⚠️ 千牛触发风控/登录失效，操作：{purpose}")
                log(f"[!] 原因：{info['reason']}")
                log("[!] 即将打开浏览器，请在浏览器中完成滑块/短信验证或重新登录。")
                log("!" * 60)
            ok = self._trigger_verify(info.get("verify_url") or verify_url,
                                      session=self.session)
            if not ok:
                if self.last_verify_outcome == "deny":
                    # 浏览器里直接是「访问被拒绝」页：没有可完成的滑块/短信，重开窗口
                    # 毫无意义。立刻转入拒绝态递增退避探测，解除后自动继续原请求。
                    log("    [等待验证] 验证窗口为拒绝页（无可完成验证），"
                        "转为递增退避探测...")
                    deny_backoff_step = _deny_wait(deny_backoff_step, "验证窗口为拒绝页")
                    wait_round = 0
                    continue
                log("    [等待验证] 验证窗口未完成（可能超时/被关闭），稍后重试...")
                if wait_round >= 2:
                    log("[!] 验证窗口连续未能完成，本轮提前结束，避免重复打开浏览器")
                    raise NeedVerifyException(info)
                safe_sleep(2)
                continue
            # 滑块/短信已通过并导出新 Cookie，直接重试原请求确认风控是否真正解除；
            # 若仍命中同一接口的拒绝态，上面的 deny 分支会接管递增退避探测。
            safe_sleep(1)

    def _trigger_verify(self, verify_url: str = "", session=None):
        # 同账号在途去重：Monitor 或其它业务线程已在为同一账号登录/验证时，不再开
        # 第二个浏览器窗口，等其完成后直接复用最新 Cookie。
        if not qn_login_begin(self.qn):
            log(f"    [*] 千牛 {self.qn} 已有登录/验证在途，等待其完成后复用 Cookie...")
            if not qn_login_wait(self.qn):
                log(f"    [!] 千牛 {self.qn} 等待在途验证超时")
                self.last_verify_outcome = "fail"
                return False
            self.reload_cookies()
            ok = self.has_cookies()
            self.last_verify_outcome = "ok" if ok else "fail"
            log("[+] 已复用进行中验证完成后的最新 Cookie" if ok
                else "    [!] 在途验证结束后仍未取得可用 Cookie")
            return ok
        try:
            return self._trigger_verify_once(verify_url, session)
        finally:
            qn_login_end(self.qn)

    def _trigger_verify_once(self, verify_url: str = "", session=None):
        import browser
        acc = store.get_qn_accounts().get(self.qn, {}) or {}
        pwd = acc.get("password", "")
        chrome = store.get_settings().get("chrome_path", "")
        # 注入「store 快照 + 触发本次风控的会话最新 Cookie」合并集：
        # - 快照作为底座（保留 httpOnly/secure/sameSite 等属性）；
        # - 触发会话在命中风控那次响应里可能已被服务端下发新凭证（如 x5sec），
        #   必须用会话最新值覆盖，否则浏览器会话对不上，打开拿不到滑块；
        # - Cookie 确实已过期（登录失效）时，淘宝会把页面重定向到登录页，
        #   此时浏览器才会回退到账号密码登录。
        snapshot = acc.get("cookies", []) or []
        jar = getattr(session, "cookies", None) if session is not None else None
        seed = _merge_cookies(snapshot, jar)
        start_url = ""
        require_business_page = False
        if verify_url and verify_url.startswith("http"):
            low = verify_url.lower()
            # verify_url 有三种来源：
            # 1) 风控响应里提取到的「可直接交互的验证页」（含 _____tmd_____/nocaptcha/x5sec），
            #    直开能更快出现滑块/点选控件；
            # 2) 业务侧统一传入的业务页（如 config.DEFAULT_VERIFY_URL 的「已卖出的宝贝」
            #    订单列表页）——这正是触发风控的那个接口所在页面。直开该页会让页面重新
            #    发起订单列表请求，从而稳定复现滑块/短信；若回退到工作台首页，首页本身
            #    不发起订单接口，只会「打开即已登录」直接导出旧 Cookie，滑块永远不触发，
            #    于是外层 guarded 反复重开浏览器最多 8 轮——这正是「一直重复打开浏览器、
            #    都进首页、没有滑块」的根因；
            # 3) punish / bixi.alicdn.com 这类「访问被拒绝」静态页，本身没有任何可完成
            #    的滑块/短信，直开只会看到空白拒绝页，这类地址仍需忽略。
            # 结论：只要不是登录页、不是静态拒绝页，就用 verify_url 作为起始页。
            static_deny = ("punish" in low) or ("bixi.alicdn.com" in low)
            is_login_page = ("login.taobao.com" in low) or ("havanalogin" in low)
            if is_login_page:
                # 登录态已失效（接口被重定向/响应中引用 login.taobao.com）：直接打开
                # 登录页往往只是白页或回跳；而打开工作台首页会因「交易」按钮被误判为
                # 已登录、导出旧 Cookie、订单接口仍旧风控（隔夜每 30 分钟空转的根因）。
                # 改为打开订单页，让浏览器重新发起订单请求：若确需登录会跳转到登录
                # 表单走账号密码登录，若只是风控则弹出滑块/短信；且只有真正进入订单页
                # 才导出 Cookie（require_business_page），由外层重新请求订单接口最终确认。
                start_url = config.DEFAULT_VERIFY_URL
                require_business_page = True
            elif not static_deny:
                start_url = verify_url
        try:
            ok = browser.verify_account(self.qn, pwd, chrome,
                                        seed_cookies=seed, start_url=start_url,
                                        require_business_page=require_business_page)
        except Exception as e:
            log(f"[!] 浏览器验证异常: {e}")
            ok = False
        self.last_verify_outcome = browser.last_outcome()
        if ok:
            self.reload_cookies()
            log("[+] 已同步浏览器验证后的最新 Cookie")
        elif self.last_verify_outcome == "deny":
            log("    [*] 验证窗口判定为拒绝页，交由外层做递增退避探测")
        return ok

    # ---------- 地址解析 ----------
    def parse_refund_address(self, addr_str: str) -> dict:
        if not addr_str or not addr_str.strip() or addr_str.strip() == "暂无退货地址":
            return {}
        url = "https://wuliu2.taobao.com/user/structAddress"
        headers = {**config.WL_HEADERS,
                   "referer": "https://qn.taobao.com/home.htm/addressstore-optimize2/edit"}
        cleaned = addr_str.replace("pdd", "").replace("拼多", "").replace("拼多多", "")
        full_url = f"{url}?fullAddress={urllib.parse.quote(cleaned)}"
        try:
            resp = self.guarded(
                lambda s: s.get(full_url, headers=headers, timeout=15),
                purpose="识别退货地址", expect_json=True,
                verify_url=config.DEFAULT_VERIFY_URL,
            )
            data = resp.json().get("data", {}) if resp.status_code == 200 else {}
            safe_sleep(0.4)
        except NeedVerifyException:
            raise
        except Exception as e:
            log(f"    ⚠️ 结构化地址接口失败: {e}")
            return {}
        return _build_parsed(data, cleaned)

    # ---------- 地址列表 / 更新 ----------
    def get_address_list(self) -> list:
        url = "https://wuliu2.taobao.com/user/querySellerContact.do"
        headers = {**config.WL_HEADERS,
                   "referer": "https://qn.taobao.com/home.htm/addressstore-optimize2"}
        try:
            resp = self.guarded(lambda s: s.get(url, headers=headers, timeout=30),
                                purpose="获取退货地址列表", expect_json=True,
                                verify_url=config.DEFAULT_VERIFY_URL)
        except NeedVerifyException:
            raise
        except Exception as e:
            log(f"    [!] 地址列表请求异常: {e}")
            return []
        safe_sleep(0.4)
        if resp.status_code != 200:
            return []
        try:
            return resp.json().get("data", [])
        except Exception:
            return []

    def probe(self, allow_verify: bool = False) -> bool:
        """低频登录态探测：只读地址列表接口，命中风控且 allow_verify=False 时返回 False。"""
        url = "https://wuliu2.taobao.com/user/querySellerContact.do"
        headers = {**config.WL_HEADERS,
                   "referer": "https://qn.taobao.com/home.htm/addressstore-optimize2"}
        try:
            resp = self.guarded(lambda s: s.get(url, headers=headers, timeout=20),
                                purpose="登录态探测", expect_json=True,
                                allow_verify=allow_verify)
            return resp.status_code == 200
        except NeedVerifyException:
            return False
        except Exception:
            return False

    def get_csrf_token(self):
        for c in self.session.cookies:
            if c.name == "XSRF-TOKEN" and "wuliu2.taobao.com" in c.domain:
                return c.value
        for c in self.session.cookies:
            if c.name == "XSRF-TOKEN" and "qn.taobao.com" in c.domain:
                return c.value
        return None

    def update_address(self, original: dict, new_info: dict, csrf: str) -> bool:
        url = "https://wuliu2.taobao.com/user/saveSellerContact.do"
        contact_name = (new_info.get("contactName") or "").strip()
        mobile = (new_info.get("mobilePhone") or "").strip()
        adr = (new_info.get("adr") or "").strip()
        if not (contact_name and mobile and adr):
            log(f"    [!] 解析结果缺少姓名/电话/地址，拒绝覆盖："
                f"姓名={contact_name or '-'} 电话={_mask_mobile(mobile) or '-'} "
                f"地址={adr or '-'}")
            return False
        division_id = str(new_info.get("divisionId") or "").strip()
        if not division_id:
            log(f"    [!] 缺少 divisionId，拒绝覆盖："
                f"省={new_info.get('provinceName', '')} "
                f"市={new_info.get('cityName', '')} "
                f"区={new_info.get('districtName', '')} 地址={adr}")
            return False
        area_id = division_id[:6] if len(division_id) >= 6 else division_id
        data = {
            "_csrf": csrf, "adr": adr, "areaId": area_id,
            "branch": original.get("branch", ""),
            "cityName": (new_info.get("cityName") or "").strip(),
            "contactId": original.get("contactId", ""),
            "contactName": contact_name, "countryName": new_info.get("countryName", "中国"),
            "ddd": original.get("ddd", ""),
            "defFetcher": str(original.get("defFetcher", False)).lower(),
            "defRefunder": str(original.get("defRefunder", False)).lower(),
            "defaultFetcher": "false", "defaultRefunder": "false",
            "districtName": (new_info.get("districtName") or "").strip(),
            "divisionId": division_id, "divisionId1": division_id,
            "ignoreCheck": "false", "mobilePhone": mobile,
            "phone": original.get("phone", ""),
            "phones[0].type": "mobile", "phones[0].value": mobile,
            "provinceName": (new_info.get("provinceName") or "").strip(),
            "telephone": original.get("telephone", ""),
            "townName": (new_info.get("townName") or "").strip(),
            "userDefinitions": original.get("userDefinitions", ""),
        }
        headers = {
            **config.WL_HEADERS,
            "content-type": "application/x-www-form-urlencoded;charset=UTF-8",
            "referer": ("https://qn.taobao.com/home.htm/addressstore-optimize2/edit"
                        f"?contactId={original.get('contactId', '')}"),
            "X-XSRF-TOKEN": csrf,
        }

        def _send(sess):
            return sess.post(url, data=data, headers=headers, timeout=30)

        def _log_req(tag: str):
            log(f"    [更新地址·请求{tag}] contactId={data.get('contactId', '')} "
                f"ignoreCheck={data.get('ignoreCheck', '')} "
                f"姓名={data.get('contactName', '')} "
                f"电话={_mask_mobile(data.get('mobilePhone', ''))} "
                f"省={data.get('provinceName', '')} 市={data.get('cityName', '')} "
                f"区={data.get('districtName', '')} 镇={data.get('townName', '')} "
                f"areaId={data.get('areaId', '')} divisionId={data.get('divisionId', '')} "
                f"adr={data.get('adr', '')}")

        def _log_resp(tag: str, resp):
            status = getattr(resp, "status_code", "?")
            text = _resp_text(resp)
            success = None
            try:
                success = resp.json().get("success")
            except Exception:
                success = None
            log(f"    [更新地址·响应{tag}] HTTP {status} success={success} "
                f"body={_log_snippet(text)}")

        try:
            _log_req("①")
            resp = self.guarded(_send, purpose="更新退货地址", expect_json=True,
                                verify_url=config.DEFAULT_VERIFY_URL)
        except NeedVerifyException:
            raise
        except Exception as e:
            log(f"    [!] 更新地址异常: {e}")
            return False
        _log_resp("①", resp)
        safe_sleep(0.8)
        try:
            if resp.json().get("success", False):
                return True
        except Exception as e:
            log(f"    [!] 更新地址响应非 JSON 解析失败: {e} body={_log_snippet(_resp_text(resp))}")
            return False
        # 首次失败：ignoreCheck 重试
        data["ignoreCheck"] = "true"
        log("    [*] 首次提交失败，ignoreCheck=true 重试...")
        try:
            _log_req("②")
            resp = self.guarded(_send, purpose="更新退货地址(ignoreCheck)", expect_json=True,
                                verify_url=config.DEFAULT_VERIFY_URL)
        except NeedVerifyException:
            raise
        except Exception as e:
            log(f"    [!] 重试异常: {e}")
            return False
        _log_resp("②", resp)
        safe_sleep(0.8)
        try:
            return resp.json().get("success", False) is True
        except Exception as e:
            log(f"    [!] 更新地址重试响应非 JSON 解析失败: {e} body={_log_snippet(_resp_text(resp))}")
            return False

    # ---------- 订单退货地址（mtop）----------
    def update_order_address(self, data_content: str) -> tuple[bool, str]:
        api_url = ("https://h5api.m.taobao.com/h5/"
                   "mtop.com.taobao.order.sold.returnaddress/1.0/")
        headers = {
            "User-Agent": config.TB_API_HEADERS["user-agent"],
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": "https://myseller.taobao.com",
            "Referer": "https://myseller.taobao.com/home.htm/trade-platform/tp/sold",
            "Sec-Fetch-Site": "same-site", "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty", "Accept-Language": "zh-CN,zh;q=0.9",
        }

        def _send(sess):
            token = self._extract_token(sess.cookies)
            t_ms = str(int(time.time() * 1000))
            sign = hashlib.md5(
                f"{token}&{t_ms}&{config.APP_KEY}&{data_content}".encode("utf-8")
            ).hexdigest()
            params = {**config.COMMON_PARAMS, "t": t_ms, "sign": sign}
            return sess.post(api_url, params=params, data={"data": data_content},
                             headers=headers, timeout=20)

        try:
            resp = self.guarded(_send, purpose="修改订单退货地址(mtop)", expect_json=True,
                                verify_url=config.DEFAULT_VERIFY_URL)
        except NeedVerifyException:
            raise
        except Exception as e:
            return False, f"请求异常:{e}"
        safe_sleep(0.4)
        try:
            result = resp.json()
            data = result.get("data") or {}
            if isinstance(data, dict) and data.get("resultType") is False:
                return False, data.get("resultEnum") or "mtop业务失败"
            for row in result.get("ret", []):
                if row == "SUCCESS::调用成功":
                    return True, ""
            return False, "mtop返回非成功"
        except Exception:
            return resp.status_code == 200, "" if resp.status_code == 200 else f"HTTP {resp.status_code}"

    # ---------- 经营诊断明细（mtop，翻页采集）----------
    def fetch_diagnosis_detail(self, api: str, kpi_type: str,
                               start_date: str, end_date: str,
                               page_no: int = 1, page_size: int = 10) -> dict:
        """采集一页经营诊断明细（首次品退 / 未及时揽收）并返回解析后的 JSON。

        接口：GET https://h5api.m.taobao.com/h5/<api>/1.0/
        签名：sign = md5(token&t&appKey&data)，其中 token 取自 Cookie 的
        ``_m_h5_tk`` 前半段，data 为 ``{"componentId":..,"params":"<json串>"}``
        序列化后的字符串（与实际发送的 data 查询参数完全一致）。
        JSONP 外层在返回后再剥离解析。风控/登录失效由 guarded 统一处理。

        参数 start_date/end_date 为 ``YYYYMMDD``。
        """
        url = f"https://h5api.m.taobao.com/h5/{api}/1.0/"
        headers = {
            "User-Agent": config.TB_API_HEADERS["user-agent"],
            "Accept": "application/json",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Origin": "https://qn.taobao.com",
            "Referer": "https://qn.taobao.com/",
            "Sec-Fetch-Site": "same-site", "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
        }
        inner = json.dumps({
            "startDate": str(start_date),
            "endDate": str(end_date),
            "data_type": "2",
            "date_type": "30d",
            "kpi_type": str(kpi_type),
            "pageNo": int(page_no),
            "pageSize": int(page_size),
            "version": "v3",
        }, ensure_ascii=False, separators=(",", ":"))
        data_content = json.dumps({
            "componentId": "tmallDiagnosisDetail",
            "params": inner,
        }, ensure_ascii=False, separators=(",", ":"))

        def _send(sess):
            token = self._extract_token(sess.cookies)
            t_ms = str(int(time.time() * 1000))
            sign = hashlib.md5(
                f"{token}&{t_ms}&{config.APP_KEY}&{data_content}".encode("utf-8")
            ).hexdigest()
            params = {
                "jsv": "2.6.1", "appKey": config.APP_KEY, "t": t_ms,
                "sign": sign, "api": api, "v": "1.0",
                "dataType": "originaljsonp", "type": "originaljsonp",
                "callback": "mtopjsonp1", "data": data_content,
            }
            return sess.get(url, params=params, headers=headers, timeout=30)

        resp = self.guarded(
            _send, purpose=f"采集诊断明细({kpi_type})", expect_json=True,
            verify_url=config.DEFAULT_VERIFY_URL)
        return _parse_jsonp(_resp_text(resp))

    @staticmethod
    def _extract_token(jar) -> str:
        raw = None
        for c in jar:
            if c.name == "_m_h5_tk":
                raw = c.value
                if "taobao.com" in (c.domain or ""):
                    break
        if not raw:
            raise Exception("Cookie 缺少 _m_h5_tk，登录失效")
        return raw.split("_")[0]

    # ---------- 订单查询 & 回查校验 ----------
    def query_order_by_tid(self, tids: str, max_retry: int = 3):
        url = "https://trade.taobao.com/trade/itemlist/asyncSold.htm"
        params = {"event_submit_do_query": "1", "_input_charset": "utf8"}
        data = {
            "isQnNew": "true", "isHideNick": "true", "prePageNo": "1", "sifg": "0",
            "action": "itemlist/SoldQueryAction", "close": "0", "pageNum": "1",
            "tabCode": "latest3Months", "useCheckcode": "false", "errorCheckcode": "false",
            "payDateBegin": "0", "rateStatus": "", "buyerNick": "", "orderStatus": "",
            "pageSize": "15", "dateEnd": "0", "endTimeBegin": "0", "endTimeEnd": "0",
            "rxOldFlag": "0", "rxSendFlag": "0", "dateBegin": "0", "tradeTag": "0",
            "rxHasSendFlag": "0", "auctionType": "0", "sellerNick": "",
            "notifySendGoodsType": "ALL", "sellerMemoFlag": "0", "useOrderInfo": "false",
            "logisticsService": "", "o2oDeliveryType": "ALL", "rxAuditFlag": "0",
            "queryOrder": "desc", "holdStatus": "0", "rxElectronicAuditFlag": "0",
            "queryMore": "false", "payDateEnd": "0", "rxWaitSendflag": "0",
            "sellerMemo": "0", "rxElectronicAllFlag": "0", "rxSuccessflag": "0",
            "unionSearchTotalNum": "0", "refund": "", "unionSearchPageNum": "",
            "bizOrderId": tids, "auctionId": "", "batchType": "bizOrderId",
            "isBatchSearch": "true",
        }

        def _send(sess):
            return sess.post(url, params=params,
                             data=urllib.parse.urlencode(data),
                             headers=config.TB_API_HEADERS, timeout=30)

        retry = 0
        while retry < max_retry:
            check_stop()
            # 账号级接口节流已统一在 guarded 内生效，此处不再重复等待。
            try:
                resp = self.guarded(_send, purpose="千牛批量查询订单号", expect_json=True,
                                    verify_url=config.DEFAULT_VERIFY_URL,
                                    order_query=True)
            except NeedVerifyException:
                raise
            except Exception as e:
                retry += 1
                log(f"    [!] 订单接口异常: {e}，重试 {retry}/{max_retry}")
                if retry >= max_retry:
                    return None
                safe_sleep(8)
                continue
            if resp.status_code != 200:
                retry += 1
                if retry >= max_retry:
                    return None
                safe_sleep(10)
                continue
            try:
                return resp.json()
            except Exception:
                retry += 1
                if retry >= max_retry:
                    return None
                safe_sleep(8)
        return None

    def verify_order_return_address(self, tid: str, expect_address_id: str) -> tuple[bool, str]:
        check_stop()
        data = self.query_order_by_tid(str(tid))
        if not data:
            return False, "回查无返回"
        orders = data.get("mainOrders", [])
        if not orders:
            return False, "回查不到该订单"
        subs = orders[0].get("subOrders", [])
        if len(subs) != 1:
            return False, "回查子订单数量异常"
        racv = subs[0].get("returnAddressVO", {}).get("returnAddressContentVO", {})
        real = str(racv.get("addressId", ""))
        if real == str(expect_address_id):
            return True, f"校验通过 addressId={real}"
        return False, f"校验不通过 期望={expect_address_id} 实际={real}"


# ==================== 地址解析工具 ====================
_ADDR_NOTE_KEYWORDS = (
    "拒收", "拒.收", "拒. 收", "直接拒", "退回", "退货", "赠品",
    "鞋盒", "鞋底", "鞋跟", "磨损", "吊牌", "穿过", "洗过",
    "香水", "少件", "缺件", "影响二次销售", "不要", "请勿",
    "备注", "纸条", "订单编号", "订单号", "原因", "保证", "必须",
    "到付", "包裹", "花盆", "门口", "联系", "密码", "派送",
    "网点异常", "无理由", "原包装", "包装破损", "包装完好",
    "配件齐全", "配件完整", "全新未",
)


def clean_address_detail(detail: str) -> str:
    if not detail:
        return ""
    s = str(detail)

    def _bracket(m):
        inner = m.group(1)
        if any(k in inner for k in _ADDR_NOTE_KEYWORDS):
            return ""
        if re.search(r"[,，。;；!！?？]", inner):
            return ""
        return inner

    s = re.sub(r"[（(【\[]([^）)】\]]*)[）)】\]]", _bracket, s)
    s = re.sub(r"\s+", "", s)
    cut = len(s)
    for kw in _ADDR_NOTE_KEYWORDS:
        idx = s.find(kw)
        if 0 <= idx < cut:
            cut = idx
    s = s[:cut]
    s = re.split(r"[,，。;；!！?？]", s)[0]
    return s.strip(" -_/\\|、.·")


def _build_parsed(data: dict, raw_addr: str) -> dict:
    raw_detail = data.get("detailAddress", "") or ""
    for part in (data.get("province", ""), data.get("city", ""),
                 data.get("county", ""), data.get("town", "")):
        part = (part or "").strip()
        if part:
            raw_detail = re.sub(rf"^\s*{re.escape(part)}", "", raw_detail)
    detail = clean_address_detail(raw_detail)
    if not detail:
        fallback = raw_addr
        for part in (data.get("province", ""), data.get("city", ""),
                     data.get("county", ""), data.get("town", "")):
            if part and fallback.startswith(part):
                fallback = fallback[len(part):]
        detail = clean_address_detail(fallback)
    return {
        "contactName": data.get("name", ""),
        "mobilePhone": data.get("mobilePhone", ""),
        "adr": detail, "detailAddress": detail,
        "provinceName": data.get("province", ""),
        "cityName": data.get("city", ""),
        "districtName": data.get("county", ""),
        "townName": data.get("town", ""),
        "divisionId": data.get("divisionId", ""),
    }


def is_valid_parsed_address(info: dict) -> bool:
    if not info:
        return False
    if not str(info.get("contactName", "")).strip():
        return False
    if not str(info.get("mobilePhone", "")).strip():
        return False
    if not str(info.get("adr", "")).strip():
        return False
    if not str(info.get("provinceName", "")).strip() and not str(info.get("cityName", "")).strip():
        return False
    if not str(info.get("divisionId", "")).strip():
        return False
    return True
