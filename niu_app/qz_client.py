# -*- coding: utf-8 -*-
"""雀手平台客户端：登录、店铺列表、订单列表、供应商退货地址。"""

import json

import requests

from . import config, store
from .common import check_stop, log, qz_relogin_lock, request_with_retry, safe_sleep


class QzClient:
    def __init__(self, session: requests.Session | None = None):
        self.session = session or requests.Session()
        self.qz = ""  # 关联的雀手账号（由 from_store 设置，供自动重登使用）
        self.last_error = ""  # 最近一次登录失败原因（供界面/状态展示）
        # 最近一次会话探测结果：ok（正常）/ expired（会话失效）/ network（网络异常无法判定）
        self.session_state = ""

    # ---------- 构造 ----------
    @classmethod
    def from_store(cls, qz: str) -> "QzClient":
        client = cls()
        client.qz = qz
        cookies = (store.get_qz_accounts().get(qz, {}) or {}).get("cookies", {}) or {}
        for k, v in cookies.items():
            client.session.cookies.set(k, v)
        return client

    def ensure_alive(self) -> bool:
        """确保当前雀手会话可用（业务调用前的按需校验 + 自愈）。

        - 心跳正常 → 直接返回 True；
        - 会话失效 → 用登录模块保存的密码自动重登一次，成功后回写 Cookie 快照，
          并把新 Cookie 同步到当前会话，继续后续业务接口调用；
        - 无账号/无密码或重登失败 → 返回 False（交由调用方提示重新登录）。
        """
        if self.get_relation_users() is not None:
            return True
        if self.session_state == "network":
            log(f"[!] 雀手 {self.qz or ''} 探测网络异常，无法确认登录态，本次不自动重登")
            return False
        return self._relogin_now()

    def _relogin_if_expired(self) -> bool:
        """业务请求中途返回 isOk=False 时调用：仅当会话确实失效才静默重登。

        - 心跳仍正常（isOk=False 属业务错误）→ 返回 False，调用方不应盲目重试；
        - 心跳因网络异常失败 → 返回 False，不把网络抖动当成登录失效；
        - 会话确实失效且重登成功 → 返回 True，调用方重试本次请求一次即可续跑。
        """
        if self.get_relation_users() is not None:
            return False
        if self.session_state == "network":
            log("[!] 雀手探测网络异常，暂不判定为登录失效，跳过自动重登")
            return False
        return self._relogin_now()

    def _relogin_now(self) -> bool:
        """执行一次静默重登（按账号加锁，避免与监测/启动/手动登录并发覆盖 Cookie）。"""
        qz = self.qz
        pwd = (store.get_qz_accounts().get(qz, {}) or {}).get("password", "")
        if not (qz and pwd):
            return False
        with qz_relogin_lock(qz):
            # 双检：等锁期间可能已被其它线程重登成功，避免重复登录覆盖新 Cookie
            if self.get_relation_users() is not None:
                self._sync_session_from_store(qz)
                return True
            if self.session_state == "network":
                log(f"[!] 雀手 {qz} 网络异常，跳过自动重登")
                return False
            log(f"[*] 雀手 {qz} 会话失效，自动重新登录...")
            fresh = QzClient()
            if not fresh.login(qz, pwd):
                log(f"[!] 雀手 {qz} 自动重登失败（{fresh.last_error or '账号或密码错误？'}）")
                store.set_qz_status(qz, False, error=fresh.last_error or "账号或密码错误")
                return False
            new_cookies = fresh.session.cookies.get_dict()
            store.set_qz_cookies(qz, new_cookies, True)
            self.session.cookies.clear()
            for k, v in new_cookies.items():
                self.session.cookies.set(k, v)
            log(f"[+] 雀手 {qz} 自动重登成功，已更新 Cookie")
            return True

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
        safe_sleep(0.3)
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
                        page_num: int = 1) -> dict | None:
        """退款管理列表。每项含 address(商家订单)、refundInfoAddress(上家订单)、
        sellerNick、shopId、tid、refundId、targetOrderId、refundMemo 等。"""
        data = self._get_refund_list_once(shop_ids, start_date, end_date, page_num)
        # 接口中途会话失效同样静默重登后重试一次，避免退款列表被静默清空
        if isinstance(data, dict) and not data.get("isOk") and self._relogin_if_expired():
            log("[*] 雀手退款接口会话失效，已自动重登，重试本次查询...")
            data = self._get_refund_list_once(shop_ids, start_date, end_date, page_num)
        if not isinstance(data, dict):
            return None
        if not data.get("isOk"):
            log(f"[!] 获取退款列表失败: {data.get('msg')}")
            return None
        return data

    def _get_refund_list_once(self, shop_ids: list, start_date: str, end_date: str,
                              page_num: int = 1) -> dict | None:
        url = f"http://{config.QZ_HOST}/AutoOrder/getRefundList"
        headers = {**config.QZ_JSON_HEADERS,
                   "Referer": f"http://{config.QZ_HOST}/autoorder/refundNew2"}
        form = [("relationShopIds[]", str(sid)) for sid in shop_ids]
        form.extend([
            ("refundId", ""), ("tid", ""), ("oid", ""),
            ("pn", str(page_num)), ("start", start_date), ("end", end_date),
            ("sync", "true"), ("isAutoOrdered", ""),
        ])
        resp = request_with_retry(self.session, "POST", url, headers=headers,
                                  data=form, timeout=25)
        if resp is None:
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
