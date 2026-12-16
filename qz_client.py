# -*- coding: utf-8 -*-
"""雀手平台客户端：登录、店铺列表、订单列表、供应商退货地址。"""

import json

import requests

import config, store
from common import (TaskStoppedException, check_stop, log, qz_login_begin,
                    qz_login_end, qz_login_wait, request_with_retry, safe_sleep)


# 退款列表接口遇 5xx（如 nginx 502 网关错误）时的额外重试。
# request_with_retry 只处理网络异常，5xx 是正常 HTTP 响应，需在此显式退避重试。
# 指数退避：4s/8s/16s/32s/64s（共 6 次尝试、5 段等待，尝试点约 0/4/12/28/60/124s，
# 可跨过约 2 分钟量级的上游故障）。
QZ_REFUND_5XX_MAX_RETRY = 6
QZ_REFUND_5XX_DELAY = 4.0


class QzClient:
    def __init__(self, session: requests.Session | None = None):
        self.session = session or requests.Session()
        self.qz = ""  # 关联的雀手账号（由 from_store 设置，供自动重登使用）
        self.last_error = ""  # 最近一次登录失败原因（供界面/状态展示）
        # 最近一次会话探测结果：ok（正常）/ expired（会话失效）/ network（网络异常无法判定）
        self.session_state = ""
        # 本会话已同步到的 Cookie 版本号；store 版本更新即代表快照被其它模块刷新
        self._cookies_ver = 0

    # ---------- 构造 ----------
    @classmethod
    def from_store(cls, qz: str) -> "QzClient":
        client = cls()
        client.qz = qz
        cookies = (store.get_qz_accounts().get(qz, {}) or {}).get("cookies", {}) or {}
        for k, v in cookies.items():
            client.session.cookies.set(k, v)
        client._cookies_ver = store.get_qz_cookies_ver(qz)
        return client

    def has_cookies(self) -> bool:
        return len(self.session.cookies) > 0

    def _sync_if_newer(self) -> bool:
        """store 中的 Cookie 快照若已被其它模块刷新，则同步到本会话。

        返回 True 表示发生了同步（本会话已换成最新 Cookie）。这是「统一登录源」的
        关键：别的线程登录成功后本会话不再用旧 Cookie 重登，而是直接复用新 Cookie。
        """
        if not self.qz:
            return False
        ver = store.get_qz_cookies_ver(self.qz)
        if ver and ver != self._cookies_ver:
            self._sync_session_from_store(self.qz)
            self._cookies_ver = ver
            self.session_state = ""
            log(f"[*] 雀手 {self.qz} 已同步其它模块刷新后的最新 Cookie")
            return True
        return False

    def _force_sync_from_store(self) -> bool:
        """无条件从 store 重新载入 Cookie（用于等待在途登录完成后复用）。"""
        if not self.qz:
            return False
        self._sync_session_from_store(self.qz)
        self._cookies_ver = store.get_qz_cookies_ver(self.qz)
        self.session_state = ""
        return self.has_cookies()

    def ensure_alive(self) -> bool:
        """确保当前雀手会话可用（业务调用前的按需校验 + 自愈）。

        - 先同步 store 中可能已被其它模块刷新的最新 Cookie；
        - 心跳正常 → 直接返回 True；
        - 会话失效 → 走「统一登录源」：同账号已有登录在途则等待复用，
          否则由本线程登录一次并写回快照，其它模块随后同步复用；
        - 无账号/无密码或重登失败 → 返回 False（交由调用方提示重新登录）。
        """
        self._sync_if_newer()
        if self.get_relation_users() is not None:
            return True
        if self.session_state == "network":
            log(f"[!] 雀手 {self.qz or ''} 探测网络异常，无法确认登录态，本次不自动重登")
            return False
        return self._relogin_now()

    def _relogin_if_expired(self) -> bool:
        """业务请求中途返回 isOk=False 时调用：仅当会话确实失效才静默重登。

        - 若快照已被其它模块刷新（版本变新）→ 同步新 Cookie 并返回 True，调用方重试；
        - 心跳仍正常（isOk=False 属业务错误）→ 返回 False，调用方不应盲目重试；
        - 心跳因网络异常失败 → 返回 False，不把网络抖动当成登录失效；
        - 会话确实失效且重登成功 → 返回 True，调用方重试本次请求一次即可续跑。
        """
        # 关键：先用版本号判断「是否已有别的模块登录成功」，有则直接复用，绝不重登。
        # 否则会用刚被新登录踢下线的旧会话探测 → 必然失败 → 再登一次 → 互踢。
        if self._sync_if_newer():
            return True
        if self.get_relation_users() is not None:
            return False
        if self.session_state == "network":
            log("[!] 雀手探测网络异常，暂不判定为登录失效，跳过自动重登")
            return False
        return self._relogin_now()

    def _relogin_now(self) -> bool:
        """执行一次静默重登（统一登录源：同账号同一时刻只允许一个登录执行者）。"""
        qz = self.qz
        pwd = (store.get_qz_accounts().get(qz, {}) or {}).get("password", "")
        if not (qz and pwd):
            return False
        if not qz_login_begin(qz):
            # 已有模块在为该账号登录/验证：阻塞等待其完成后直接复用最新 Cookie
            log(f"[*] 雀手 {qz} 已有登录在途，等待其完成后复用 Cookie...")
            if not qz_login_wait(qz):
                log(f"[!] 雀手 {qz} 等待在途登录超时")
                return False
            if not self._force_sync_from_store():
                log(f"[!] 雀手 {qz} 在途登录结束后仍未取得可用 Cookie")
                return False
            log(f"[+] 雀手 {qz} 已复用进行中登录完成后的最新 Cookie")
            return True
        try:
            # 单飞权到手后先看快照是否已被更新（登记前/等待期间可能恰好完成）
            if self._sync_if_newer():
                return True
            log(f"[*] 雀手 {qz} 会话失效，自动重新登录...")
            fresh = QzClient()
            if not fresh.login(qz, pwd):
                log(f"[!] 雀手 {qz} 自动重登失败（{fresh.last_error or '账号或密码错误？'}）")
                store.set_qz_status(qz, False, error=fresh.last_error or "账号或密码错误")
                return False
            new_cookies = fresh.session.cookies.get_dict()
            # 写回快照会递增版本号，其它等待/运行中的模块据此同步复用同一份最新 Cookie
            store.set_qz_cookies(qz, new_cookies, True)
            self.session.cookies.clear()
            for k, v in new_cookies.items():
                self.session.cookies.set(k, v)
            self._cookies_ver = store.get_qz_cookies_ver(qz)
            self.session_state = ""
            log(f"[+] 雀手 {qz} 自动重登成功，已更新 Cookie")
            return True
        finally:
            qz_login_end(qz)

    def _sync_session_from_store(self, qz: str):
        """把 store 中该账号最新的 Cookie 同步到当前会话（其它线程刚重登完时用）。"""
        cookies = (store.get_qz_accounts().get(qz, {}) or {}).get("cookies", {}) or {}
        if not cookies:
            return
        self.session.cookies.clear()
        for k, v in cookies.items():
            self.session.cookies.set(k, v)

    # ---------- 登录 ----------
    def login(self, username: str, password: str) -> bool:
        login_page = (
            f"http://{config.QZ_HOST}/LoginUI/index"
            "?redirectURL=%2FAutoOrder%2FAllTradeNew"
        )
        request_with_retry(self.session, "GET", login_page,
                           headers=config.BASE_HEADERS, timeout=15)
        safe_sleep(0.4)
        check_stop()

        login_url = f"http://{config.QZ_HOST}/LoginUI/doLogin"
        data = {"userName": username, "password": password, "remember": False}
        resp = request_with_retry(self.session, "POST", login_url,
                                  headers=config.BASE_HEADERS, data=data, timeout=15)
        if resp is None:
            self.last_error = "网络异常，登录请求失败"
            log("[!] 雀手登录请求失败（网络异常）")
            return False
        try:
            result = resp.json()
        except Exception:
            self.last_error = f"登录返回非 JSON：{resp.text[:120]}"
            log(f"[!] 雀手登录返回非 JSON: {resp.text[:200]}")
            return False
        ok = bool(result.get("isOk") or result.get("ok"))
        if ok:
            self.last_error = ""
            log("[+] 雀手登录成功")
        else:
            self.last_error = str(result.get("msg") or result.get("message") or result)
            log(f"[!] 雀手登录失败: {result}")
        return ok

    # ---------- 店铺 ----------
    def get_relation_users(self) -> list | None:
        """返回该雀手账号下的全部店铺：[{shopName, shopId, ...}]"""
        url = f"http://{config.QZ_HOST}/AutoOrder/getRelationUser"
        headers = {**config.BASE_HEADERS, "X-Requested-With": "XMLHttpRequest"}
        resp = request_with_retry(self.session, "GET", url, headers=headers, timeout=15)
        if resp is None:
            # 重试耗尽仍是网络异常：无法据此判定会话失效
            self.session_state = "network"
            return None
        try:
            data = resp.json()
        except Exception:
            log(f"[!] 店铺列表解析失败: {resp.text[:200]}")
            # 能拿到响应但解析不出 JSON，通常是登录页/风控页，视为会话失效
            self.session_state = "expired"
            return None
        if not data.get("isOk"):
            log("[!] 获取店铺失败，雀手会话可能已失效")
            self.session_state = "expired"
            return None
        self.session_state = "ok"
        return data.get("res", [])

    def get_shop_ids_by_name(self, shop_name: str) -> list:
        users = self.get_relation_users() or []
        return [str(i["shopId"]) for i in users
                if i.get("shopName") == shop_name and i.get("shopId") is not None]

    # ---------- 订单 ----------
    def get_trade_list(self, shop_ids: list, start_date: str, end_date: str,
                       page_num: int = 1) -> dict | None:
        data = self._get_trade_list_once(shop_ids, start_date, end_date, page_num)
        # 接口中途返回 isOk=False 通常是 Cookie 过期：静默重登后重试本次查询一次，
        # 避免翻页中途掉登录导致订单被静默丢弃（case1「接口调用过程中过期」）。
        if isinstance(data, dict) and not data.get("isOk") and self._relogin_if_expired():
            log("[*] 雀手订单接口会话失效，已自动重登，重试本次查询...")
            data = self._get_trade_list_once(shop_ids, start_date, end_date, page_num)
        return data

    def _get_trade_list_once(self, shop_ids: list, start_date: str, end_date: str,
                             page_num: int = 1) -> dict | None:
        url = f"http://{config.QZ_HOST}/AutoOrder/getTradeListForAutoOrder"
        form = [("relationShopIds[]", str(sid)) for sid in shop_ids]
        form.extend([
            ("timeType", "created"), ("start", start_date), ("end", end_date),
            ("tid", ""), ("orderId", ""), ("memoType", "seller"), ("buyerNick", ""),
            ("receiverMobile", ""), ("status", "WAIT_BUYER_CONFIRM_GOODS"),
            ("targetOrderId", ""), ("waybillCode", ""), ("receiverInclude", "1"),
            ("receiverState", ""), ("receiverCity", ""), ("titleInclude", "true"),
            ("itemTitle", ""), ("numlidInclude", "false"), ("itemNumlid", ""),
            ("outerIdInclude", "true"), ("itemOuterId", ""), ("colorInclude", "true"),
            ("itemColor", ""), ("sellerMemo", ""), ("orderFlag", "0"),
            ("deliverFlag", "0"), ("orderBy", "0"), ("is_cloud_order", "0"),
            ("cloud_send", "0"), ("storeName", ""), ("tradeType", "-1"),
            ("cgFailType", ""), ("gtPaymentMin", ""), ("gtPaymentMax", ""),
            ("profitRateMin", ""), ("orderUser", ""), ("autoOrderTradeId", ""),
            ("isQianNiuFaHuo", "0"), ("pn", str(page_num)), ("sync", "true"),
        ])
        cookies_before = self.session.cookies.get_dict().copy()
        resp = request_with_retry(self.session, "POST", url,
                                  headers=config.QZ_JSON_HEADERS, data=form, timeout=20)
        if resp is None:
            return None
        safe_sleep(0.5)
        check_stop()
        # 防止接口污染雀手 cookie
        cookies_after = self.session.cookies.get_dict()
        if cookies_before != cookies_after:
            for k, v in cookies_before.items():
                self.session.cookies.set(k, v)
        try:
            return resp.json()
        except Exception:
            log(f"[!] 订单接口解析失败: {resp.text[:200]}")
            return None

    # ---------- 退款管理（模块三）----------
    def get_refund_list(self, shop_ids: list, start_date: str, end_date: str,
                        page_num: int = 1, tid: str = "",
                        status: str = "WAIT_SELLER_CONFIRM_GOODS") -> dict | None:
        """退款管理列表。每项含 address(商家订单)、refundInfoAddress(上家订单)、
        sellerNick、shopId、tid、refundId、targetOrderId、refundMemo 等。

        tid 非空时按订单号定向查询（用于备注写入后的回读校验）；
        status 默认「待商家收货」，传空串表示不限退款状态（回读已流转订单用）。
        """
        data = self._get_refund_list_once(shop_ids, start_date, end_date, page_num, tid,
                                          status)
        # 接口中途会话失效同样静默重登后重试一次，避免退款列表被静默清空
        if isinstance(data, dict) and not data.get("isOk") and self._relogin_if_expired():
            log("[*] 雀手退款接口会话失效，已自动重登，重试本次查询...")
            data = self._get_refund_list_once(shop_ids, start_date, end_date, page_num, tid,
                                              status)
        if not isinstance(data, dict):
            return None
        if not data.get("isOk"):
            log(f"[!] 获取退款列表失败: {data.get('msg')}")
            return None
        return data

    def _get_refund_list_once(self, shop_ids: list, start_date: str, end_date: str,
                              page_num: int = 1, tid: str = "",
                              status: str = "WAIT_SELLER_CONFIRM_GOODS") -> dict | None:
        url = f"http://{config.QZ_HOST}/AutoOrder/getRefundList"
        headers = {**config.QZ_JSON_HEADERS,
                   "Referer": f"http://{config.QZ_HOST}/autoorder/refundNew2"}
        # 表单需与页面 /autoorder/refundNew2 的查询参数保持一致（页面为全量提交）。
        # 其中 status=WAIT_SELLER_CONFIRM_GOODS 对应「退款管理 → 待商家收货」tab
        # 的 data-status；timeType=created 为页面的时间字段语义。二者缺一会导致
        # 后端不按该状态过滤（实测缺少 timeType 时 status 被忽略）。
        form = [("relationShopIds[]", str(sid)) for sid in shop_ids]
        form.extend([
            ("refundId", ""), ("tid", str(tid or "")), ("oid", ""),
            ("pn", str(page_num)), ("start", start_date), ("end", end_date),
            ("sync", "true"), ("isAutoOrdered", ""),
            ("title", ""), ("memo", ""), ("orderUser", ""),
            ("status", status or ""),
            ("targetRefundStatus", ""), ("goodsStatus", ""), ("sidNo", ""),
            ("refundType", ""), ("dealFinish", "0"), ("speed_refund", ""),
            ("newCloudOrder", "false"), ("printedCloudOrder", "false"),
            ("waitPerfect", "false"), ("waitPerfectVal", ""),
            ("waitDeal", "false"), ("platformIntervene", "false"),
            ("sidChange", "false"), ("repeatSid", "false"), ("gtPayment", ""),
            ("refundMemo", ""), ("memoType", "seller"), ("sellerMemo", ""),
            ("targetOrderId", ""), ("isCloud", ""), ("address", ""),
            ("numIid", ""), ("refundSort", ""), ("reason", ""),
            ("isPinTui", ""), ("targetTimeOut", ""), ("timeType", "created"),
            ("isDifferentAddresses", "false"), ("isQianNiuFaHuo", "0"),
        ])
        # 5xx（nginx 502 等）是正常 HTTP 响应、不会触发 request_with_retry，
        # 这里显式退避重试，避免一次网关抖动就把整轮查询判为失败。
        resp = None
        attempt = 0
        while attempt < QZ_REFUND_5XX_MAX_RETRY:
            attempt += 1
            resp = request_with_retry(self.session, "POST", url, headers=headers,
                                      data=form, timeout=25)
            if resp is None:
                return None
            if resp.status_code < 500:
                break
            if attempt < QZ_REFUND_5XX_MAX_RETRY:
                # 指数退避：4s/8s/16s/32s/64s
                wait = QZ_REFUND_5XX_DELAY * (2 ** (attempt - 1))
                log(f"    [!] 退款列表网关错误 {resp.status_code}"
                    f"（{attempt}/{QZ_REFUND_5XX_MAX_RETRY}），{wait:g}s 后重试")
                safe_sleep(wait)
            else:
                log(f"    [!] 退款列表网关错误 {resp.status_code}"
                    f"（{attempt}/{QZ_REFUND_5XX_MAX_RETRY}），不再重试")
        if resp is None or resp.status_code >= 500:
            status = resp.status_code if resp is not None else "-"
            log(f"[!] 退款列表连续 {attempt} 次网关错误（最后一次 {status}），放弃本次查询")
            return None
        safe_sleep(0.3)
        check_stop()
        try:
            data = resp.json()
        except Exception:
            log(f"[!] 退款列表解析失败: {resp.text[:200]}")
            return None
        return data if isinstance(data, dict) else None

    def update_refund_memo(self, refund_id, value: str = "1") -> bool:
        """更新订单的“处理备注(refundMemo)”。GET /AutoOrder/refundMemo。"""
        url = f"http://{config.QZ_HOST}/AutoOrder/refundMemo"
        headers = {**config.BASE_HEADERS,
                   "X-Requested-With": "XMLHttpRequest",
                   "Referer": f"http://{config.QZ_HOST}/autoorder/refundNew2"}
        params = {"refundId": str(refund_id), "refundMemo": str(value)}
        resp = request_with_retry(self.session, "GET", url, headers=headers,
                                  params=params, timeout=20)
        safe_sleep(0.3)
        check_stop()
        if resp is None:
            return False
        try:
            data = resp.json()
            return bool(data.get("isOk"))
        except Exception:
            # 有些环境返回纯文本 true
            return resp.text.strip().lower() in ("true", "1", "ok")

    def get_shop_addr(self, target_shop_list: list) -> dict:
        """批量查询供应商退货地址。"""
        clean = []
        for item in target_shop_list:
            try:
                clean.append({"targetShopId": int(item["targetShopId"]),
                              "plat": int(item.get("plat", 4))})
            except (ValueError, TypeError):
                continue
        data = self._get_shop_addr_once(clean)
        # 中途会话失效：静默重登后重试一次，避免供应商地址批量查询整批为空
        if isinstance(data, dict) and not data.get("isOk") and self._relogin_if_expired():
            log("[*] 雀手供应商地址接口会话失效，已自动重登，重试本次查询...")
            data = self._get_shop_addr_once(clean)
        if not isinstance(data, dict):
            return {}
        return data.get("res", {}) if data.get("isOk") else {}

    def _get_shop_addr_once(self, clean: list) -> dict | None:
        url = f"http://{config.QZ_HOST}/AutoOrder/batchQueryTargetRefundAddr"
        headers = {**config.QZ_JSON_HEADERS,
                   "Referer": f"http://{config.QZ_HOST}/AutoOrder/AllTradeNew"}
        resp = request_with_retry(self.session, "POST", url, headers=headers,
                                  data={"data": json.dumps(clean, separators=(",", ":"))},
                                  timeout=15)
        if resp is None:
            return None
        try:
            return resp.json()
        except Exception:
            return None
